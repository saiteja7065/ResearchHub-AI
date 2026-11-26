from typing import List, Dict, Any, Optional, Generator
from services import llm
from services.vector_db import vector_db
from services.context_compressor import context_compressor
import json


class ChatAgentService:
    def __init__(self):
        self.model = llm.LLM_MODEL

    def _search_context(self, workspace_id: str, query: str, top_k: int = 5, paper_id: Optional[str] = None) -> List[str]:
        """Search Qdrant for relevant document chunks based on the user's query."""
        from qdrant_client.http import models
        collection_name = vector_db.collection_name(workspace_id)

        # After a restart, index this workspace now rather than waiting for the full background rebuild
        from services.indexer import ensure_workspace_indexed
        ensure_workspace_indexed(workspace_id)

        # Skip embedding the query entirely when the workspace has nothing indexed
        if not vector_db.collection_exists(collection_name):
            return []

        # Encode the query
        query_embedding = vector_db.model.encode([query])[0]

        # Search in Qdrant with optional metadata filtering by paper_id
        query_filter = None
        if paper_id:
            query_filter = models.Filter(
                must=[
                    models.FieldCondition(
                        key="paper_id",
                        match=models.MatchValue(value=paper_id)
                    )
                ]
            )

        # Retrieve a broader set of chunks for the compressor to evaluate
        search_limit = max(15, top_k * 3)
        results = vector_db.qdrant.search(
            collection_name=collection_name,
            query_vector=query_embedding.tolist(),
            query_filter=query_filter,
            limit=search_limit,
        )

        raw_chunks = [{"text": hit.payload.get("text", ""), "score": hit.score} for hit in results if hit.payload]
        compressed_chunks = context_compressor.compress(raw_chunks)

        # Return up to top_k of the highest quality, deduplicated chunks
        return compressed_chunks[:top_k]

    def _search_context_balanced(self, workspace_id: str, query: str, top_k: int = 8, paper_id: Optional[str] = None) -> List[str]:
        """
        Retrieval for workspace-wide analysis (summaries, contradictions, gaps).
        Questions like "do these papers contradict each other?" barely resemble any chunk, so the
        similarity cutoff would drop everything, and plain top-k can be filled by a single paper.
        Instead: take a wide candidate set, pick chunks round-robin across papers so each one is
        represented, and label every chunk with its paper's title so the model can attribute claims.
        """
        from qdrant_client.http import models
        from services.indexer import ensure_workspace_indexed
        from utils.supabase_client import supabase

        collection_name = vector_db.collection_name(workspace_id)
        ensure_workspace_indexed(workspace_id)
        if not vector_db.collection_exists(collection_name):
            return []

        query_filter = None
        if paper_id:
            query_filter = models.Filter(must=[models.FieldCondition(key="paper_id", match=models.MatchValue(value=paper_id))])

        results = vector_db.qdrant.search(
            collection_name=collection_name,
            query_vector=vector_db.model.encode([query])[0].tolist(),
            query_filter=query_filter,
            limit=max(60, top_k * 6),
        )

        # Group hits by paper, keeping each paper's hits in relevance order
        by_paper: Dict[str, List[str]] = {}
        for hit in results:
            if hit.payload and hit.payload.get("text"):
                by_paper.setdefault(hit.payload.get("paper_id", ""), []).append(hit.payload["text"])

        titles: Dict[str, str] = {}
        try:
            rows = supabase.table("papers").select("id, title").in_("id", list(by_paper.keys())).execute().data or []
            titles = {r["id"]: r.get("title") or "Untitled" for r in rows}
        except Exception as e:
            print(f"[ChatAgent] Could not load paper titles: {e}")

        # Round-robin across papers so no single paper crowds out the others
        ordered: List[Dict[str, Any]] = []
        queues = [(pid, list(texts)) for pid, texts in by_paper.items()]
        while any(q for _, q in queues):
            for pid, q in queues:
                if q:
                    ordered.append({"text": f"[Paper: {titles.get(pid, 'Untitled')}]\n{q.pop(0)}", "score": 1.0})

        return context_compressor.compress(ordered, min_score=0.0)[:top_k]

    def _build_messages(self, workspace_id: str, user_message: str, chat_history: Optional[List[Dict[str, str]]] = None, paper_id: Optional[str] = None):
        """Shared helper to build context + messages for both chat() and chat_stream()."""
        context_chunks = self._search_context(workspace_id, user_message, paper_id=paper_id)
        truncated_chunks = [chunk[:1000] + "..." if len(chunk) > 1000 else chunk for chunk in context_chunks]
        context_text = "\n\n---\n\n".join(truncated_chunks) if truncated_chunks else "No relevant documents found in this workspace."

        system_prompt = f"""You are ResearchHub AI, an expert research assistant. You help users analyze and understand academic papers and research documents that have been uploaded to their workspace.

You have access to the following relevant excerpts from the user's research documents:

<context>
{context_text}
</context>

Instructions:
- Answer questions based on the provided context from the user's uploaded documents.
- If the context doesn't contain relevant information, say so clearly and provide general knowledge if helpful.
- Be concise, accurate, and scholarly in your responses.
- When citing information, mention it comes from the uploaded documents.
- Format your responses with clear structure when needed (bullet points, numbered lists, etc.)"""

        messages = [{"role": "system", "content": system_prompt}]
        if chat_history:
            messages.extend(chat_history[-10:])
        messages.append({"role": "user", "content": user_message})

        return messages, len(context_chunks)

    def chat(
        self,
        workspace_id: str,
        user_message: str,
        chat_history: Optional[List[Dict[str, str]]] = None,
        paper_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Main chat method (non-streaming):
        1. Retrieves relevant context from Qdrant (RAG)
        2. Builds a prompt with the context
        3. Calls the Groq-hosted LLM for a response
        """
        messages, context_used = self._build_messages(workspace_id, user_message, chat_history, paper_id)
        response_text = llm.complete(messages, temperature=0.7, max_tokens=2048)

        return {
            "response": response_text,
            "context_used": context_used,
            "model": self.model,
        }

    def stream_tokens(self, messages: List[Dict[str, str]], temperature: float) -> Generator[str, None, str]:
        """
        Yield SSE token events as they arrive from the LLM; the generator's return value is the full text,
        so callers using `text = yield from ...` can store the finished answer.
        """
        parts = []
        for chunk in llm.stream(messages, temperature=temperature, max_tokens=2048):
            if not chunk.choices:
                continue
            token = chunk.choices[0].delta.content
            if token:
                parts.append(token)
                yield f"data: {json.dumps({'token': token})}\n\n"
        return "".join(parts)

chat_agent = ChatAgentService()
