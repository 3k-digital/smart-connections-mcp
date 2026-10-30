#!/usr/bin/env python3
"""
Smart Connections MCP Server
Exposes Smart Connections vector database to Claude Code via MCP protocol
"""

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import List, Dict
import numpy as np
from sentence_transformers import SentenceTransformer

import smart_env_v3

from mcp.server.models import InitializationOptions
import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server


class SmartConnectionsDatabase:
    """Interface to Smart Connections .smart-env vector database"""

    def __init__(self, vault_path: str):
        self.vault_path = Path(vault_path)
        self.smart_env_path = self.vault_path / ".smart-env"
        self.multi_path = self.smart_env_path / "multi"

        # Lazy load embedding model (same as Smart Connections uses). With a v3
        # store the active plugin model decides; the legacy store is bge-micro.
        self.model = None
        self._loaded_model_name = None
        self.model_name = 'TaylorAI/bge-micro-v2'
        self.query_prefix = ''
        self.store_info = 'legacy multi/*.ajson'

        # Cache for embeddings
        self.embeddings_cache: Dict[str, Dict] = {}
        self.embeddings_loaded = False  # Lazy loading flag
        # The HTTP server lives for days; the plugin keeps re-embedding.
        # Reload when the .ajson set changed, checked at most every 30 s.
        self._snapshot = None
        self._last_check = 0.0
        self.reload_check_interval = 30.0

    def ensure_model_loaded(self):
        """Lazy load the embedding model on first use"""
        if self.model is None or self._loaded_model_name != self.model_name:
            self.model = SentenceTransformer(self.model_name)
            self._loaded_model_name = self.model_name

    def _ajson_snapshot(self):
        """Cheap change detector over the files the active store reads."""
        if smart_env_v3.is_v3(self.smart_env_path):
            model = smart_env_v3.active_model(self.smart_env_path)
            fp = model["fingerprint"] if model else None
            stats = []
            for p in smart_env_v3.snapshot_files(self.smart_env_path, fp or ""):
                st = p.stat() if p.exists() else None
                stats.append((st.st_mtime, st.st_size) if st else None)
            return ("v3", fp, tuple(stats))
        count, newest = 0, 0.0
        for p in self.multi_path.glob("*.ajson"):
            count += 1
            newest = max(newest, p.stat().st_mtime)
        return count, newest

    def _item_text(self, item: Dict) -> str:
        """Stored text (legacy) or the block's line range read from the note (v3)."""
        if item.get('text'):
            return item['text']
        lines = item.get('lines') or []
        if len(lines) != 2:
            return ''
        try:
            note = (self.vault_path / item['path']).read_text(encoding='utf-8').splitlines()
            return '\n'.join(note[lines[0] - 1:lines[1]])
        except (OSError, TypeError, ValueError):
            return ''

    def _load_v3(self) -> bool:
        """Load the Smart Environment v3 store; False if no usable active model."""
        model = smart_env_v3.active_model(self.smart_env_path)
        if not model or not model["query_model"]:
            print(f"[smart-connections-mcp] v3 store, but no supported active model: {model}",
                  file=sys.stderr, flush=True)
            return False
        cache, skipped = smart_env_v3.load_cache(self.smart_env_path, model)
        self.model_name = model["query_model"]
        self.query_prefix = model["query_prefix"]
        self.store_info = f"v3 {model['model_key']} ({model['fingerprint']})"
        self.embeddings_cache = cache
        self.embeddings_loaded = True
        print(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [smart-connections-mcp] loaded "
            f"{len(cache)} vectors, {self.store_info}, {skipped} block refs without vector",
            file=sys.stderr, flush=True,
        )
        return True

    def load_embeddings(self):
        """Load the embedding store; reload when it changed since the last load."""
        if self.embeddings_loaded:
            now = time.monotonic()
            if now - self._last_check < self.reload_check_interval:
                return
            self._last_check = now
            if self._ajson_snapshot() == self._snapshot:
                return

        if smart_env_v3.is_v3(self.smart_env_path):
            self._snapshot = self._ajson_snapshot()
            self._last_check = time.monotonic()
            if self._load_v3():
                return

        if not self.multi_path.exists():
            return
        self.model_name = 'TaylorAI/bge-micro-v2'
        self.query_prefix = ''
        self.store_info = 'legacy multi/*.ajson'

        if self.embeddings_loaded:
            now = time.monotonic()
            if now - self._last_check < self.reload_check_interval:
                return
            self._last_check = now
            if self._ajson_snapshot() == self._snapshot:
                return
        # Build into a local dict and swap at the end, so concurrent searches
        # keep using the old index instead of a half-loaded one.
        cache: Dict[str, Dict] = {}
        self._snapshot = self._ajson_snapshot()
        self._last_check = time.monotonic()

        # bge-micro-v2 produces 384-d vectors. Track first valid dim,
        # reject vectors that don't match (catches half-written ajson during re-embed races).
        expected_dim = None
        skipped_bad_vec = 0

        count = 0
        for ajson_file in self.multi_path.glob("*.ajson"):
            try:
                import json
                with open(ajson_file, 'r', encoding='utf-8') as f:
                    content = f.read().strip()

                    # .ajson files are formatted as:
                    # "key1": {value1},
                    # "key2": {value2},
                    # We need to wrap in braces and remove trailing comma
                    if content and not content.startswith('{'):
                        # Remove trailing comma and wrap in braces
                        content = '{' + content.rstrip(',').strip() + '}'

                    # Parse the JSON structure
                    data = json.loads(content)

                    for key, item in data.items():
                        if 'embeddings' in item and 'TaylorAI/bge-micro-v2' in item['embeddings']:
                            vec = item['embeddings']['TaylorAI/bge-micro-v2'].get('vec')

                            # Validate: must be a non-empty list of numbers, dim >= 2.
                            # Smart-Connections writes ajson incrementally — during
                            # re-embed races we may see empty/scalar/partial vec.
                            # A bad vec downstream raises numpy "only length-1 arrays
                            # can be converted to Python scalars" in np.dot.
                            if not isinstance(vec, list) or len(vec) < 2:
                                skipped_bad_vec += 1
                                continue

                            arr = np.array(vec, dtype=np.float32)
                            if arr.ndim != 1 or not np.isfinite(arr).all():
                                skipped_bad_vec += 1
                                continue

                            if expected_dim is None:
                                expected_dim = arr.size
                            elif arr.size != expected_dim:
                                skipped_bad_vec += 1
                                continue

                            # Reject zero-norm vectors (would produce NaN on normalize).
                            if float(np.linalg.norm(arr)) == 0.0:
                                skipped_bad_vec += 1
                                continue

                            # smart_blocks entries lack a 'path' field; derive it from the key
                            # (format: "smart_blocks:<path>#<heading>...").
                            path = item.get('path')
                            if not path and ':' in key:
                                path = key.split(':', 1)[1].split('#', 1)[0]

                            # Store in cache
                            cache[key] = {
                                'path': path,
                                'vector': arr,
                                'text': item.get('text', ''),
                                'key': key,
                                'lines': item.get('lines', []),
                                'metadata': item.get('metadata', {})
                            }
                            count += 1
            except Exception:
                # Skip malformed files
                continue

        self.embeddings_cache = cache
        self.embeddings_loaded = True
        print(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [smart-connections-mcp] loaded "
            f"{count} vectors from {self._snapshot[0]} ajson files",
            file=sys.stderr, flush=True,
        )
        if skipped_bad_vec:
            print(
                f"[smart-connections-mcp] skipped {skipped_bad_vec} entries "
                f"with malformed/partial vectors (expected_dim={expected_dim})",
                file=sys.stderr,
            )

    def semantic_search(self, query: str, limit: int = 10, min_similarity: float = 0.3) -> List[Dict]:
        """
        Perform semantic search against the vector database

        Args:
            query: Natural language query
            limit: Maximum number of results
            min_similarity: Minimum cosine similarity threshold (0-1)

        Returns:
            List of results with path, score, and metadata
        """
        # Embeddings first: loading them decides which query model is needed
        self.load_embeddings()
        self.ensure_model_loaded()

        # Encode query
        query_vec = self.model.encode(self.query_prefix + query)
        query_vec = query_vec / np.linalg.norm(query_vec)  # Normalize

        # Compute similarities
        results = []
        for key, item in self.embeddings_cache.items():
            vec = item['vector']
            vec = vec / np.linalg.norm(vec)  # Normalize

            # Cosine similarity
            similarity = float(np.dot(query_vec, vec))

            if similarity >= min_similarity:
                results.append({
                    'key': key,
                    'path': item['path'],
                    'similarity': similarity,
                    'lines': item.get('lines'),
                    'metadata': item.get('metadata', {}),
                    'text_preview': self._item_text(item)[:200]
                })

        # Sort by similarity descending
        results.sort(key=lambda x: x['similarity'], reverse=True)

        return results[:limit]

    def find_related(self, file_path: str, limit: int = 10) -> List[Dict]:
        """
        Find notes related to a specific file

        Args:
            file_path: Path to file (relative to vault)
            limit: Maximum number of results

        Returns:
            List of related files
        """
        # Lazy load embeddings on first use
        self.load_embeddings()

        # Find the embedding for this file
        target_key = f"smart_sources:{file_path}"

        if target_key not in self.embeddings_cache:
            return []

        target_vec = self.embeddings_cache[target_key]['vector']
        target_vec = target_vec / np.linalg.norm(target_vec)

        # Find similar
        results = []
        for key, item in self.embeddings_cache.items():
            if key == target_key:
                continue  # Skip self

            # Only compare to other sources, not blocks
            if not key.startswith('smart_sources:'):
                continue

            vec = item['vector']
            vec = vec / np.linalg.norm(vec)

            similarity = float(np.dot(target_vec, vec))

            results.append({
                'key': key,
                'path': item['path'],
                'similarity': similarity,
                'metadata': item.get('metadata', {})
            })

        results.sort(key=lambda x: x['similarity'], reverse=True)
        return results[:limit]

    def get_context_blocks(self, query: str, max_blocks: int = 5) -> List[Dict]:
        """
        Get best context blocks for a query (for RAG)

        Args:
            query: Query string
            max_blocks: Maximum number of blocks to return

        Returns:
            List of block contents with metadata
        """
        # Embeddings first: loading them decides which query model is needed
        self.load_embeddings()
        self.ensure_model_loaded()

        query_vec = self.model.encode(self.query_prefix + query)
        query_vec = query_vec / np.linalg.norm(query_vec)

        results = []
        for key, item in self.embeddings_cache.items():
            # Only get blocks, not full files
            if not key.startswith('smart_blocks:'):
                continue

            vec = item['vector']
            vec = vec / np.linalg.norm(vec)

            similarity = float(np.dot(query_vec, vec))

            if similarity > 0.4:  # Higher threshold for blocks
                results.append({
                    'key': key,
                    'path': item['path'],
                    'similarity': similarity,
                    'lines': item.get('lines'),
                    'text': self._item_text(item)
                })

        results.sort(key=lambda x: x['similarity'], reverse=True)
        return results[:max_blocks]


async def main():
    import sys
    import logging

    # Setup logging to stderr
    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr, format='%(asctime)s - %(levelname)s - %(message)s')
    logger = logging.getLogger(__name__)

    logger.debug("Starting smart-connections-mcp server...")

    # Get vault path from environment
    vault_path = os.getenv('OBSIDIAN_VAULT_PATH')
    if not vault_path:
        raise ValueError("OBSIDIAN_VAULT_PATH environment variable not set")

    logger.debug(f"Vault path: {vault_path}")

    # Initialize database
    db = SmartConnectionsDatabase(vault_path)
    logger.debug("Database initialized")

    # Create MCP server
    server = Server("smart-connections-mcp")
    logger.debug("MCP server created")

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        """List available tools"""
        return [
            types.Tool(
                name="semantic_search",
                description="Search vault using semantic similarity (not keyword matching). Finds notes related to query meaning, not just exact words.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Natural language query describing what to search for"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results (default: 10)",
                            "default": 10
                        },
                        "min_similarity": {
                            "type": "number",
                            "description": "Minimum similarity threshold 0-1 (default: 0.3)",
                            "default": 0.3
                        }
                    },
                    "required": ["query"]
                }
            ),
            types.Tool(
                name="find_related",
                description="Find notes related to a specific file path. Like Smart Connections sidebar in Obsidian.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "File path relative to vault root (e.g., 'DailyNotes/2025-10-25.md')"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results (default: 10)",
                            "default": 10
                        }
                    },
                    "required": ["file_path"]
                }
            ),
            types.Tool(
                name="get_context_blocks",
                description="Get best text blocks for a query (for RAG/context building). Returns actual text content.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Query to find relevant context for"
                        },
                        "max_blocks": {
                            "type": "integer",
                            "description": "Maximum number of blocks (default: 5)",
                            "default": 5
                        }
                    },
                    "required": ["query"]
                }
            )
        ]

    @server.call_tool()
    async def handle_call_tool(
        name: str, arguments: dict | None
    ) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
        """Handle tool execution requests"""
        import json

        if arguments is None:
            arguments = {}

        try:
            if name == "semantic_search":
                results = db.semantic_search(
                    query=arguments['query'],
                    limit=arguments.get('limit', 10),
                    min_similarity=arguments.get('min_similarity', 0.3)
                )

                return [
                    types.TextContent(
                        type="text",
                        text=json.dumps({
                            "query": arguments['query'],
                            "results_count": len(results),
                            "results": results
                        }, indent=2)
                    )
                ]

            elif name == "find_related":
                results = db.find_related(
                    file_path=arguments['file_path'],
                    limit=arguments.get('limit', 10)
                )

                return [
                    types.TextContent(
                        type="text",
                        text=json.dumps({
                            "source_file": arguments['file_path'],
                            "related_count": len(results),
                            "related_files": results
                        }, indent=2)
                    )
                ]

            elif name == "get_context_blocks":
                results = db.get_context_blocks(
                    query=arguments['query'],
                    max_blocks=arguments.get('max_blocks', 5)
                )

                return [
                    types.TextContent(
                        type="text",
                        text=json.dumps({
                            "query": arguments['query'],
                            "blocks_count": len(results),
                            "blocks": results
                        }, indent=2)
                    )
                ]

            else:
                raise ValueError(f"Unknown tool: {name}")

        except Exception as e:
            raise RuntimeError(f"Tool execution error: {str(e)}")

    # Run the server using stdin/stdout streams
    logger.debug("Starting stdio server...")
    async with stdio_server() as (read_stream, write_stream):
        logger.debug("stdio server started, running MCP server...")
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="smart-connections-mcp",
                server_version="0.1.0",
                capabilities=types.ServerCapabilities(
                    tools=types.ToolsCapability(),
                ),
            ),
        )
        logger.debug("MCP server finished")


if __name__ == "__main__":
    asyncio.run(main())
