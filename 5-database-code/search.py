"""Hybrid search (design.md, Retrieval steps 3–6, and the improvement job's steps 6-8): keyword (Postgres
full-text) and vector (HNSW on the collection's embedding space), fused by reciprocal rank fusion, then the
reranker (`none`: the fused order, flagged as skipped), an optional rewrite on a miss, and neighbours."""

from __future__ import annotations

import json
import logging
import uuid

from psycopg import sql

from rag_engine.core import cost, usage
from rag_engine.core.errors import EngineError, ProviderError
from rag_engine.core.faults import Faults
from rag_engine.core.ports import RerankOutcome
from rag_engine.core.retry import with_retry
from rag_engine.db import vector_literal

logger = logging.getLogger("rag_engine.search")


def fuse(rankings: list[list[str]], k: int) -> list[tuple[str, float]]:
    """Equal scores are ordered by the last ranking (the search by meaning), never by the random id first: the same
    question on the same documents finds the same order after every upload."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, pid in enumerate(ranking, start=1):
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (k + rank)
    last = {pid: rank for rank, pid in enumerate(rankings[-1])} if rankings else {}
    return sorted(scores.items(), key=lambda item: (-item[1], last.get(item[0], len(last)), item[0]))


def _scope(conn, tenant_id: str, collection_ids: list[str], filters: dict | None) -> tuple[int, int, str, str, dict]:
    rows = conn.execute(
        "SELECT c.id, c.embedding_space_id, c.metadata_filter_keys, s.dimensions, s.model, s.provider, s.task_settings "
        "FROM collections c "
        "JOIN embedding_spaces s ON s.id = c.embedding_space_id WHERE c.tenant_id = %s AND c.id = ANY(%s::uuid[])",
        (tenant_id, collection_ids)).fetchall()
    if len(rows) != len(set(collection_ids)):
        raise EngineError("collection not found", code="not_found", status=404)
    spaces = {r["embedding_space_id"] for r in rows}
    if len(spaces) > 1:
        raise EngineError("these collections use different embedding models", code="mixed_embedding_models",
                          status=400)
    declared = sorted(set.intersection(*(set(r["metadata_filter_keys"] or []) for r in rows)))
    for key in (filters or {}):
        if key not in declared:
            text = f"unknown filter key {key!r}; " + (f"the declared keys are: {', '.join(declared)}" if declared else
                                                      "no filter key is declared (`metadata_filter_keys` of the collection)")
            raise EngineError(text, code="unknown_filter_key", status=400,
                              extra={"errors": [{"field": f"filters.{key}", "message": text}]})
    first = rows[0]
    return (first["embedding_space_id"], first["dimensions"], first["model"], first["provider"],
            first["task_settings"])


def _pass(engine, *, tenant_id: str, collection_ids: list[str], filters: dict | None, query: str, scope: tuple,
          allow_keyword_only: bool, request_id: str | None, deadline: float | None, tag: str) -> dict:
    """One search: reserve and embed the query, keyword + vector, fuse. Returns the fused ids with their
    scores, the mode, the best cosine similarity (None without a vector) and `capped` / `coverage_stat`."""
    s, db = engine.settings, engine.db
    space_id, dims, space_model, provider, tasks = scope
    coverage_stat: str | None = None
    with db.tx(tenant_id) as conn:
        # The query embedding reserves its worst-case cost against the ingest_search share (all tenants
        # together) and the tenant's cap; a refused reservation means the day's share is used up.
        now = engine.clock.now()
        reserved = usage.embed_cost_inr(s, len(query))
        reservation = cost.reserve(engine, conn, share=cost.INGEST_SEARCH, tenant_id=tenant_id, amount=reserved,
                                   now=now, expires_at=cost.reservation_expiry(s, now, s.request_model_budget_seconds))
        is_capped = reservation is None

    mode, vector = ("keyword_only", None) if is_capped else ("hybrid", None)
    if not is_capped:
        try:  # no connection is held during the model call
            refusal = s.space_refusal(provider, tasks)
            if refusal:
                raise ProviderError(refusal, retryable=False)
            result = with_retry(lambda: engine.embedder.embed_query(query, model=space_model), what="embed_query",
                                base=s.retry_base_seconds, cap=s.retry_cap_seconds, attempts=s.retry_max_attempts,
                                deadline=deadline)
            vector = result.embeddings[0].values
        except ProviderError as exc:
            with db.tx(tenant_id) as conn:
                cost.release(conn, reservation)
            if not allow_keyword_only:
                raise EngineError(f"the embedding model is unavailable ({exc.reason})", code="embedder_unavailable",
                                  status=503, retry_after=10)
            mode = "keyword_only"
        except BaseException:  # anything else ends the search: the day's money it held is free again at once
            with db.tx(tenant_id) as conn:
                cost.release(conn, reservation)
            raise

    params = {"t": tenant_id, "c": collection_ids, "q": query, "n_kw": s.keyword_top, "n_vec": s.vector_top,
              "f": json.dumps(filters or {})}
    meta_filter = sql.SQL(" AND d.metadata @> %(f)s::jsonb") if filters else sql.SQL("")
    base_where = sql.SQL("p.tenant_id = %(t)s AND p.collection_id = ANY(%(c)s::uuid[]) AND p.space_id = {sid} "
                         "AND d.status = 'ready'").format(sid=sql.Literal(space_id)) + meta_filter
    best_cosine: float | None = None
    supported_ids: set[str] = set()  # found by keyword, or close enough by vector: what a rerank may promote
    with db.tx(tenant_id) as conn:
        keyword = conn.execute(sql.SQL(
            "SELECT p.id FROM passages p JOIN documents d ON d.id = p.document_id AND d.generation = p.generation, "
            "websearch_to_tsquery('english', %(q)s) q WHERE {w} AND p.tsv @@ q "
            "ORDER BY ts_rank_cd(p.tsv, q) DESC, p.ordinal, p.id LIMIT %(n_kw)s").format(w=base_where), params).fetchall()
        if not keyword:
            # Each word is quoted: a web address in the question holds signs the query language reads as its own.
            keyword = conn.execute(sql.SQL(
                "SELECT p.id FROM passages p JOIN documents d ON d.id = p.document_id AND d.generation = p.generation, "
                "to_tsquery('english', (SELECT string_agg('''' || replace(replace(lexeme, '\\', '\\\\'), '''', '''''') || '''', ' | ') FROM unnest(tsvector_to_array(to_tsvector('english', %(q)s))) AS lexeme)) q "
                "WHERE {w} AND p.tsv @@ q "
                "ORDER BY ts_rank_cd(p.tsv, q) DESC, p.ordinal, p.id LIMIT %(n_kw)s").format(w=base_where), params).fetchall()

        vec_ids: list[str] = []
        if vector is not None:
            cast = db.vector_info(conn).cast(dims)
            conn.execute(sql.SQL("SET LOCAL hnsw.ef_search = {}").format(sql.Literal(s.hnsw_ef_search)))
            if db.vector.iterative_scan:
                conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            params["v"] = vector_literal(vector)
            rows = conn.execute(sql.SQL(
                "SELECT p.id, (p.embedding::{cast}) <=> %(v)s::{cast} AS dist FROM passages p "
                "JOIN documents d ON d.id = p.document_id AND d.generation = p.generation "
                "WHERE {w} AND p.embedding IS NOT NULL ORDER BY (p.embedding::{cast}) <=> %(v)s::{cast} "
                "LIMIT %(n_vec)s").format(cast=cast, w=base_where), params).fetchall()
            rows.sort(key=lambda r: (r["dist"], str(r["id"])))  # exact order after the approximate scan
            vec_ids = [str(r["id"]) for r in rows]
            if rows and rows[0]["dist"] is not None:
                best_cosine = 1.0 - float(rows[0]["dist"])
            supported_ids |= {str(r["id"]) for r in rows
                              if r["dist"] is not None and 1.0 - float(r["dist"]) >= s.answer_min_score_cosine}
            embed_inr = usage.embed_cost_inr(s, result.billable_characters)
            cost.settle(conn, reservation_id=reservation, share=cost.INGEST_SEARCH, tenant_id=tenant_id,
                        day=usage.ist_day(engine.clock.now()), inr=embed_inr)
            if Faults(s.test_fault_file).get("usage") == "fail":
                coverage_stat = "incomplete"
            else:
                try:
                    usage.record(conn, tenant_id=tenant_id, now=engine.clock.now(), kind="embed", model=result.model,
                                 input_units=result.billable_characters, output_units=0,
                                 inr=embed_inr, request_id=request_id,
                                 call_id=f"{request_id or 'req'}:{tag}:{uuid.uuid4().hex[:8]}")
                except Exception:
                    coverage_stat = "incomplete"
    supported_ids |= {str(r["id"]) for r in keyword}
    fused = fuse([[str(r["id"]) for r in keyword], vec_ids], s.rrf_k)
    return {"mode": mode, "fused": fused, "supported": supported_ids, "best_cosine": best_cosine, "capped": is_capped,
            "coverage_stat": coverage_stat}


def _passage_rows(engine, tenant_id: str, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    with engine.db.tx(tenant_id) as conn:
        rows = conn.execute(
            "SELECT p.id, p.document_id, p.text, p.page_start, p.page_end, p.section_path, p.page_approximate, p.locator, p.url, "
            "d.title, d.metadata "
            "FROM passages p JOIN documents d ON d.id = p.document_id WHERE p.tenant_id = %s AND p.id = ANY(%s::uuid[])",
            (tenant_id, ids)).fetchall()
    return {str(r["id"]): {
        "passage_id": str(r["id"]),
        "document_id": str(r["document_id"]),
        "title": r["title"] or "",
        "page": r["page_start"],
        **({"page_end": r["page_end"] if r["page_end"] is not None else r["page_start"]}
           if r["page_start"] is not None else {}),
        **({"section": r["section_path"]} if r["section_path"] else {}),
        "locator": r["locator"],
        "url": r["url"],
        "text": r["text"],
        "metadata": r["metadata"],
        **({"page_approximate": True} if r["page_approximate"] else {}),
    } for r in rows}


def retrieve(engine, *, tenant_id: str, collection_ids: list[str], query: str, filters: dict | None,
             top_k: int, allow_keyword_only: bool = False, request_id: str | None = None,
             deadline: float | None = None, record_search: bool = False, rerank: bool = True,
             rerank_timeout: float | None = None, rewriter=None, share: str = cost.INGEST_SEARCH) -> dict:
    """`rerank=False` skips the model rerank (J6 with RAG_RERANK_SEARCH=off). `rewriter(query) -> str | None`
    (J5 only) is called once, and only when the first search misses: a weak rerank score or a weak best
    cosine. Its result is searched again and fused with the first search by reciprocal rank."""
    s, db = engine.settings, engine.db
    with db.tx(tenant_id) as conn:
        scope = _scope(conn, tenant_id, collection_ids, filters)
    first = _pass(engine, tenant_id=tenant_id, collection_ids=collection_ids, filters=filters, query=query, scope=scope,
                  allow_keyword_only=allow_keyword_only, request_id=request_id, deadline=deadline, tag="q")
    mode, fused, is_capped = first["mode"], first["fused"], first["capped"]
    coverage_stat, best_cosine = first["coverage_stat"], first["best_cosine"]
    want = max(top_k * 3, top_k, s.rerank_candidates)
    texts = _passage_rows(engine, tenant_id, [pid for pid, _ in fused[:want]])
    items_to_rerank = [(pid, texts[pid]["text"], texts[pid].get("title", "")) for pid, _ in fused if pid in texts]

    if not rerank:
        outcome = RerankOutcome([it[0] for it in items_to_rerank], "skipped", "disabled")
    elif is_capped and engine.reranker.name != "none":
        outcome = RerankOutcome([it[0] for it in items_to_rerank], "skipped", "daily_budget")
    else:
        head = items_to_rerank[: s.rerank_candidates]
        outcome = engine.reranker.rerank(query, head, timeout=rerank_timeout)
        if len(items_to_rerank) > len(head):  # the rerank reorders only its candidates; the rest keep fused order
            outcome = RerankOutcome(outcome.order + [it[0] for it in items_to_rerank[len(head):]], outcome.status,
                                    outcome.reason, outcome.model, outcome.units, outcome.scores,
                                    outcome.input_tokens, outcome.output_tokens)

    if outcome.status == "applied" and outcome.model:
        if Faults(s.test_fault_file).get("usage") == "fail":
            coverage_stat = "incomplete"
        else:
            try:
                # The rerank is a model call like the answer: its rupees go to the usage row and to the share's spend.
                rerank_inr = usage.generate_cost_inr(s, outcome.input_tokens, outcome.output_tokens)
                with engine.db.tx(tenant_id) as conn:
                    usage.record(conn, tenant_id=tenant_id, now=engine.clock.now(), kind="rerank", model=outcome.model,
                                 input_units=outcome.input_tokens or outcome.units or len(outcome.order),
                                 output_units=outcome.output_tokens,
                                 inr=rerank_inr, request_id=request_id,
                                 call_id=f"{request_id or 'req'}:r:{uuid.uuid4().hex[:8]}")
                    if rerank_inr:
                        cost.settle(conn, reservation_id=None, share=share, tenant_id=tenant_id,
                                    day=usage.ist_day(engine.clock.now()), inr=rerank_inr)
            except Exception:
                coverage_stat = "incomplete"
    # The two scales are kept apart: `rerank_top` is the model's best 0-10 score over 10 (None unless the
    # rerank applied), `best_cosine` the best vector similarity (None without a vector).
    rerank_top = (max(outcome.scores.values()) / 10.0
                  if outcome.status == "applied" and outcome.scores else None)

    order = list(outcome.order)
    if outcome.status == "applied" and s.answer_min_score_cosine:
        # The rerank reorders what the search found; it cannot lift a passage the search never matched (no
        # keyword hit and a vector similarity under the floor) above one it did, so text that only asks to be
        # ranked high stays behind the real matches (design.md, settled 3).
        order = ([pid for pid in order if pid in first["supported"]]
                 + [pid for pid in order if pid not in first["supported"]])
    scores = dict(fused)
    if (rewriter is not None and mode == "hybrid"
            and ((rerank_top is not None and rerank_top < s.rewrite_below_score)
                 or (best_cosine is not None and best_cosine < s.rewrite_below_cosine))):
        new_query = rewriter(query)
        if new_query:
            try:
                second = _pass(engine, tenant_id=tenant_id, collection_ids=collection_ids, filters=filters,
                               query=new_query, scope=scope, allow_keyword_only=True, request_id=request_id,
                               deadline=deadline, tag="q2")
            except EngineError:
                second = None  # a failed second search is ignored
            if second is not None:
                coverage_stat = coverage_stat or second["coverage_stat"]
                extra = [pid for pid, _ in second["fused"][:want]]
                texts.update(_passage_rows(engine, tenant_id, [pid for pid in extra if pid not in texts]))
                merged = fuse([order, [pid for pid in extra if pid in texts]], s.rrf_k)
                order = [pid for pid, _ in merged if pid in texts]
                scores = {**dict(second["fused"]), **scores}
                if second["best_cosine"] is not None:
                    best_cosine = max(best_cosine if best_cosine is not None else -1.0, second["best_cosine"])

    now_ist = engine.clock.now().astimezone(usage.IST).date()
    if record_search or coverage_stat == "incomplete":
        usage.record_stat(engine, tenant_id=tenant_id, day=now_ist, searches=1 if record_search else 0, coverage=coverage_stat)

    results = []
    for pid in order[:top_k]:
        if pid in texts:
            item = dict(texts[pid])
            item["score"] = round(scores.get(pid, 0.0), 6)
            results.append(item)
    out = {"mode": mode, "rerank": outcome.status, "results": results,
           "_scores": {"rerank_top": rerank_top, "best_cosine": best_cosine}}
    if outcome.reason:
        out["rerank_reason"] = outcome.reason
    return out


def neighbours_of(engine, tenant_id: str, hits: list[dict], n: int) -> list[dict]:
    """Passages with ordinal +/- n in the same section of the same document and generation as a hit
    (design.md Retrieval 6). A passage cut before sections has no `section_id`, so it brings none.
    Returned in hit order, nearest first; hits themselves and duplicates are left out."""
    if n <= 0 or not hits:
        return []
    ids = [h["passage_id"] for h in hits]
    with engine.db.tx(tenant_id) as conn:
        rows = conn.execute(
            "SELECT h.id AS hit_id, h.ordinal AS hit_ordinal, p.id, p.document_id, p.text, p.page_start, p.page_end, "
            "p.section_path, p.page_approximate, p.locator, p.url, p.ordinal, d.title, d.metadata "
            "FROM passages h JOIN passages p ON p.document_id = h.document_id AND p.generation = h.generation "
            "AND p.space_id = h.space_id "
            "AND p.section_id = h.section_id AND p.ordinal BETWEEN h.ordinal - %s AND h.ordinal + %s AND p.id <> h.id "
            "JOIN documents d ON d.id = p.document_id AND d.generation = p.generation AND d.status = 'ready' "
            "WHERE h.tenant_id = %s AND p.tenant_id = %s AND h.id = ANY(%s::uuid[]) AND h.section_id IS NOT NULL",
            (n, n, tenant_id, tenant_id, ids)).fetchall()
    by_hit: dict[str, list] = {}
    for r in rows:
        by_hit.setdefault(str(r["hit_id"]), []).append(r)
    seen, out = set(ids), []
    for pid in ids:
        for r in sorted(by_hit.get(pid, []), key=lambda r: (abs(r["ordinal"] - r["hit_ordinal"]), r["ordinal"])):
            nid = str(r["id"])
            if nid in seen:
                continue
            seen.add(nid)
            out.append({
                "passage_id": nid, "document_id": str(r["document_id"]), "title": r["title"] or "",
                "page": r["page_start"],
                **({"page_end": r["page_end"] if r["page_end"] is not None else r["page_start"]}
                   if r["page_start"] is not None else {}),
                **({"section": r["section_path"]} if r["section_path"] else {}),
                "locator": r["locator"], "url": r["url"], "text": r["text"], "metadata": r["metadata"],
                **({"page_approximate": True} if r["page_approximate"] else {})})
    return out
