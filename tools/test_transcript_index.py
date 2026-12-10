# ruff: noqa
import sys
from pathlib import Path
import json
import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)
if "/workspace" not in sys.path:
    sys.path.append("/workspace")

from tools.transcript_index import (
    check_has_vec,
    TranscriptIndexer,
    chunk_text,
    extract_frontmatter,
    format_search_results,
    init_schema,
    get_db,
)


@pytest.fixture
def temp_db(tmp_path):
    db_file = str(tmp_path / "test_index.db")
    con = get_db(db_file, load_vec=True)
    init_schema(con)
    con.close()
    return db_file


def test_chunk_text():
    # Empty
    assert chunk_text("") == []
    # Short
    assert chunk_text("Hello world", max_chars=100) == ["Hello world"]
    # Long text with paragraphs
    paras = ["Para " + str(i) + " " + ("content " * 20) for i in range(5)]
    full_text = "\n\n".join(paras)
    chunks = chunk_text(full_text, max_chars=150, overlap=30)
    assert len(chunks) >= 5
    for c in chunks:
        assert len(c) <= 250


def test_extract_frontmatter():
    doc = """---
name: Test Rule
category: rules
description: A test description
---
# Body
This is the markdown body.
"""
    fm, body = extract_frontmatter(doc)
    assert fm.get("name") == "Test Rule"
    assert fm.get("category") == "rules"
    assert "This is the markdown body." in body

    # No frontmatter
    doc2 = "Plain markdown text"
    fm2, body2 = extract_frontmatter(doc2)
    assert fm2 == {}
    assert body2 == "Plain markdown text"


def test_schema_init(temp_db):
    con = get_db(temp_db, load_vec=True)
    cur = con.cursor()
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    assert "meta" in tables
    assert "indexed_files" in tables
    assert "conversations" in tables
    assert "memory_fts" in tables
    assert "transcript_fts" in tables
    assert "channel_fts" in tables
    assert "memory_chunks" in tables
    assert "transcript_chunks" in tables
    assert "channel_chunks" in tables
    if check_has_vec(con):
        assert "vec_memory" in tables
        assert "vec_transcripts" in tables
        assert "vec_channel" in tables
    con.close()


def test_indexing_and_hybrid_search(tmp_path):
    db_file = str(tmp_path / "hybrid_test.db")
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    
    # Create test memory files
    doc1 = mem_dir / "nas_hang.md"
    doc1.write_text("""---
title: Synology Log Driver Hang
category: scars
description: Docker logs hanging indefinitely
---
DSM SQLite log driver hangs indefinitely on Host 2 when querying docker logs without tail.
Always use ha_get_state or check disk logs instead.
""")

    doc2 = mem_dir / "shopping.md"
    doc2.write_text("""---
title: Shopping Advisor Rule
category: rules
description: Amazon product recommendations
---
Product sourcing and gear recommendations must invoke shopping-advisor and amazon_serpapi.py.
Retrieve verified 1P Prime ASINs and defect review audits.
""")

    indexer = TranscriptIndexer(db_file)
    # Monkeypatch MEMORY_DIR for test
    import tools.transcript_index as ti
    orig_mem = ti.MEMORY_DIR
    ti.MEMORY_DIR = str(mem_dir)

    try:
        stats = indexer.sync_all(force=True, embed=True, scope="memory")
        assert stats["memory_files_indexed"] == 2
        assert stats["memory_chunks"] >= 2

        # 1. Exact match query
        res_exact = indexer.search("Synology Log Driver Hang", target="memory", mode="hybrid")
        assert len(res_exact["memory"]) >= 1
        top_match = res_exact["memory"][0]
        assert "Synology Log Driver Hang" in top_match["title"]
        assert top_match["match_type"] in ("hybrid", "exact_lexical")
        assert "rrf_score" in top_match

        # 2. Semantic query with different wording
        res_semantic = indexer.search("buying items on amazon prime", target="memory", mode="hybrid")
        assert len(res_semantic["memory"]) >= 1
        top_sem = res_semantic["memory"][0]
        assert "Shopping" in top_sem["title"]
        assert top_sem["match_type"] in ("hybrid", "semantic_vector")

        # 3. Test pure FTS mode
        res_fts = indexer.search("ASINs", target="memory", mode="fts")
        assert len(res_fts["memory"]) >= 1
        assert res_fts["memory"][0]["match_type"] == "exact_lexical"

        # 4. Format search results helper
        fmt = format_search_results(res_exact)
        assert "Search Results for" in fmt
        assert "Synology" in fmt

        # 5. Stats endpoint
        st = indexer.stats()
        assert st["indexed_memory_files"] == 2
        assert st["vector_chunks"]["memory"] >= 2
    finally:
        ti.MEMORY_DIR = orig_mem
        indexer.close()


def test_channel_indexing_and_search(tmp_path):
    db_file = str(tmp_path / "channel_test.db")
    ch_file = tmp_path / "channel_history.json"
    
    mock_channel_data = {
        "1542081375287640084": [
            {
                "id": "1001",
                "channel_name": "zero-chat",
                "author": "Ryan",
                "timestamp": "2026-09-30 20:00:00",
                "content": "Let's investigate the PostgreSQL RRF claims versus SQLite embedded vectors"
            },
            {
                "id": "1002",
                "channel_name": "zero-chat",
                "author": "Zero",
                "timestamp": "2026-09-30 20:01:00",
                "content": "Handled. FastEmbed ONNX runs in 11ms on CPU with sqlite-vec and zero daemons"
            }
        ]
    }
    ch_file.write_text(json.dumps(mock_channel_data))

    import tools.transcript_index as ti
    orig_ch = ti.CHANNEL_HISTORY_PATH
    ti.CHANNEL_HISTORY_PATH = str(ch_file)
    indexer = TranscriptIndexer(db_file)

    try:
        stats = indexer.sync_all(force=True, embed=True, scope="channel")
        assert stats["channel_messages_indexed"] == 2
        assert stats["channel_chunks"] == 2

        # Hybrid search on channel
        res = indexer.search("PostgreSQL versus SQLite", target="channel", mode="hybrid")
        assert len(res["channel"]) >= 1
        top = res["channel"][0]
        assert top["author"] == "Ryan"
        assert "rrf_score" in top
    finally:
        ti.CHANNEL_HISTORY_PATH = orig_ch
        indexer.close()


def test_transcript_indexing_and_search(tmp_path):
    db_file = str(tmp_path / "transcript_test.db")
    brain_dir = tmp_path / "brain"
    conv_dir = brain_dir / "conv_abc123" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    t_file = conv_dir / "transcript.jsonl"

    lines = [
        {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-09-30T21:00:00Z", "content": "How do we configure Dockhand and Tautulli backups?"},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-09-30T21:00:05Z", "content": "Dockhand and Tautulli run in SQLite WAL mode. Always checkpoint before copying DB files."}
    ]
    t_file.write_text("\n".join(json.dumps(item) for item in lines) + "\n")

    import tools.transcript_index as ti
    orig_brain = ti.BRAIN_DIR
    ti.BRAIN_DIR = str(brain_dir)
    indexer = TranscriptIndexer(db_file)

    try:
        stats = indexer.sync_all(force=True, embed=True, scope="transcripts", depth="full")
        assert stats["transcripts_indexed"] == 1
        assert stats["transcript_steps"] == 2
        assert stats["transcript_chunks"] == 2

        # Search transcripts
        res = indexer.search("SQLite WAL mode checkpoint", target="transcripts", mode="hybrid")
        assert len(res["transcripts"]) >= 1
        assert res["transcripts"][0]["conversation_id"] == "conv_abc123"
    finally:
        ti.BRAIN_DIR = orig_brain
        indexer.close()


def test_prune_missing(tmp_path):
    db_file = str(tmp_path / "prune_test.db")
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    
    doc1 = mem_dir / "temp_doc.md"
    doc1.write_text("---\ntitle: Temporary\n---\nTemporary content to be pruned.")

    import tools.transcript_index as ti
    orig_mem = ti.MEMORY_DIR
    ti.MEMORY_DIR = str(mem_dir)
    indexer = TranscriptIndexer(db_file)

    try:
        indexer.sync_all(force=True, embed=True, scope="memory")
        assert indexer.stats()["indexed_memory_files"] == 1
        assert indexer.stats()["vector_chunks"]["memory"] == 1

        # Delete the file and prune
        doc1.unlink()
        p_stats = indexer.prune_missing()
        assert p_stats["memory_pruned"] == 1
        assert indexer.stats()["indexed_memory_files"] == 0
        assert indexer.stats()["vector_chunks"]["memory"] == 0
    finally:
        ti.MEMORY_DIR = orig_mem
        indexer.close()


def test_mmr_diversity_reranking(tmp_path):
    import numpy as np

    db_file = str(tmp_path / "mmr_test.db")
    indexer = TranscriptIndexer(db_file)
    try:
        v_cluster_1 = (np.array([1.0, 0.0] + [0.0] * 382, dtype=np.float32)).tobytes()
        v_cluster_2 = (np.array([0.99, 0.14] + [0.0] * 382, dtype=np.float32)).tobytes()
        v_novel = (np.array([0.0, 1.0] + [0.0] * 382, dtype=np.float32)).tobytes()

        bm25_list = [
            {"file_path": "/mem/doc_a.md", "file_name": "doc_a.md", "category": "scars", "title": "Cluster Doc A", "description": "", "snippet": "A", "bm25_score": -5.0},
            {"file_path": "/mem/doc_b.md", "file_name": "doc_b.md", "category": "scars", "title": "Cluster Doc B", "description": "", "snippet": "B", "bm25_score": -4.8},
            {"file_path": "/mem/doc_c.md", "file_name": "doc_c.md", "category": "rules", "title": "Novel Doc C", "description": "", "snippet": "C", "bm25_score": -4.5},
        ]
        vec_list = [
            {"chunk_id": 1, "distance": 0.1, "_embedding": v_cluster_1, "file_path": "/mem/doc_a.md", "file_name": "doc_a.md", "category": "scars", "title": "Cluster Doc A", "description": "", "content": "A"},
            {"chunk_id": 2, "distance": 0.12, "_embedding": v_cluster_2, "file_path": "/mem/doc_b.md", "file_name": "doc_b.md", "category": "scars", "title": "Cluster Doc B", "description": "", "content": "B"},
            {"chunk_id": 3, "distance": 0.15, "_embedding": v_novel, "file_path": "/mem/doc_c.md", "file_name": "doc_c.md", "category": "rules", "title": "Novel Doc C", "description": "", "content": "C"},
        ]

        fused = indexer._fuse_memory_rrf(bm25_list, vec_list, limit=2, k=60, mmr_lambda=0.7)
        assert len(fused) == 2
        assert fused[0]["file_path"] == "/mem/doc_a.md"
        # MMR promotes orthogonal Novel Doc C over near-duplicate Cluster Doc B for slot 2
        assert fused[1]["file_path"] == "/mem/doc_c.md"
    finally:
        indexer.close()


def test_asymptotic_recency_decay_floor(tmp_path):
    import time
    from tools.transcript_index import compute_recency_multiplier

    # Brand new memory = 1.0
    assert compute_recency_multiplier(0.0) == 1.0
    # 30 days (1 half-life) = 0.95
    assert abs(compute_recency_multiplier(30.0) - 0.95) < 1e-4
    # 10 years old never drops below 0.90 floor
    assert compute_recency_multiplier(3650.0) >= 0.90
    assert abs(compute_recency_multiplier(3650.0) - 0.90) < 1e-4

    # Verify tie-breaking across two equally ranked candidates where one is fresh and one is 180 days old
    db_file = str(tmp_path / "recency_test.db")
    indexer = TranscriptIndexer(db_file)
    try:
        now = time.time()
        with indexer.con:
            indexer.con.execute(
                "INSERT INTO indexed_files (path, mtime, size, item_count, indexed_at) VALUES (?, ?, 100, 1, 'now')",
                ("/mem/old_doc.md", now - 180 * 86400),
            )
            indexer.con.execute(
                "INSERT INTO indexed_files (path, mtime, size, item_count, indexed_at) VALUES (?, ?, 100, 1, 'now')",
                ("/mem/new_doc.md", now),
            )

        # Give old_doc rank 1 in BM25 and rank 2 in vector; give new_doc rank 2 in BM25 and rank 1 in vector
        # Without recency tie-breaker, both have identical raw RRF score (1/61 + 1/62)
        bm25_list = [
            {"file_path": "/mem/old_doc.md", "file_name": "old_doc.md", "category": "scars", "title": "Old Doc", "description": "", "snippet": "old", "bm25_score": -5.0},
            {"file_path": "/mem/new_doc.md", "file_name": "new_doc.md", "category": "scars", "title": "New Doc", "description": "", "snippet": "new", "bm25_score": -5.0},
        ]
        vec_list = [
            {"chunk_id": 1, "distance": 0.1, "_embedding": None, "file_path": "/mem/new_doc.md", "file_name": "new_doc.md", "category": "scars", "title": "New Doc", "description": "", "content": "new"},
            {"chunk_id": 2, "distance": 0.1, "_embedding": None, "file_path": "/mem/old_doc.md", "file_name": "old_doc.md", "category": "scars", "title": "Old Doc", "description": "", "content": "old"},
        ]

        fused = indexer._fuse_memory_rrf(bm25_list, vec_list, limit=2, k=60)
        assert fused[0]["file_path"] == "/mem/new_doc.md"
        assert fused[0]["recency_multiplier"] == 1.0
        assert fused[1]["file_path"] == "/mem/old_doc.md"
        assert 0.90 <= fused[1]["recency_multiplier"] < 0.91
    finally:
        indexer.close()


def test_embedding_proxy_fast_path(tmp_path, monkeypatch):
    import base64
    import numpy as np
    import urllib.request
    import tools.transcript_index as ti

    db_file = str(tmp_path / "proxy_test.db")
    indexer = TranscriptIndexer(db_file, use_proxy=True)
    try:
        monkeypatch.setattr(ti, "_EMBEDDING_MODEL", None)
        fake_vec = np.ones(384, dtype=np.float32) / np.sqrt(384)
        fake_b64 = base64.b64encode(fake_vec.tobytes()).decode("ascii")

        called_urls = []

        class DummyResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def getcode(self):
                return 200

            def read(self):
                return json.dumps({"embedding_b64": fake_b64}).encode("utf-8")

        def fake_urlopen(req, timeout=8.0):
            called_urls.append(req.full_url)
            return DummyResp()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(
            ti,
            "get_embedding_model",
            lambda: (_ for _ in ()).throw(AssertionError("Local model should not load when proxy succeeds")),
        )

        res = indexer.search("test proxy embedding query", target="memory", mode="hybrid", limit=3)
        assert len(called_urls) == 1
        assert "/api/embed?q=" in called_urls[0]
        assert res["mode"] == "hybrid"
    finally:
        indexer.close()


def test_search_proxy_timeout_and_cold_load_disabled(tmp_path, monkeypatch):
    """Verify search(..., proxy_timeout=5.0, allow_cold_model_load=False) passes 5.0s timeout to /api/embed

    and falls back to FTS5 without calling get_embedding_model() if proxy fails.
    """
    import urllib.request
    import urllib.error
    import tools.transcript_index as ti

    db_file = str(tmp_path / "timeout_test.db")
    indexer = TranscriptIndexer(db_file, use_proxy=True, busy_timeout_ms=5000)
    try:
        monkeypatch.setattr(ti, "_EMBEDDING_MODEL", None)

        recorded_timeouts = []

        def failing_urlopen(req, timeout=8.0):
            recorded_timeouts.append(timeout)
            raise urllib.error.URLError("Connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)

        local_model_called = False

        def mock_get_embedding_model():
            nonlocal local_model_called
            local_model_called = True
            return None

        monkeypatch.setattr(ti, "get_embedding_model", mock_get_embedding_model)

        # When allow_cold_model_load=False:
        # 1. proxy timeout is respected (5.0s)
        # 2. get_embedding_model() is NOT called
        # 3. hybrid mode gracefully falls back to fts
        res = indexer.search(
            "test timeout fallback",
            target="memory",
            mode="hybrid",
            limit=3,
            proxy_timeout=5.0,
            allow_cold_model_load=False,
        )
        assert recorded_timeouts == [5.0]
        assert not local_model_called
        assert res["mode"] == "fts"

        # When allow_cold_model_load=True (default), get_embedding_model() IS called on proxy failure
        recorded_timeouts.clear()
        local_model_called = False
        res2 = indexer.search(
            "test timeout fallback with cold load allowed",
            target="memory",
            mode="hybrid",
            limit=3,
            proxy_timeout=3.5,
            allow_cold_model_load=True,
        )
        assert recorded_timeouts == [3.5]
        assert local_model_called
    finally:
        indexer.close()


def test_transcript_indexer_custom_busy_timeout(tmp_path):
    """Verify TranscriptIndexer accepts custom busy_timeout_ms."""
    db_file = str(tmp_path / "busy_timeout_test.db")
    indexer = TranscriptIndexer(db_file, busy_timeout_ms=5000)
    try:
        assert indexer.busy_timeout_ms == 5000
        cur = indexer.con.cursor()
        timeout_val = cur.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout_val == 5000
    finally:
        indexer.close()


def test_is_public_memory_entry_allowlist():
    from tools.transcript_index import _is_public_memory_entry

    assert _is_public_memory_entry("/workspace/memory/public/arch.md", "public") is True
    assert _is_public_memory_entry("/workspace/memory/crab_cavern/decisions.md", "crab_cavern") is True
    assert _is_public_memory_entry("/workspace/memory/public/sub/note.md", "public/sub") is True

    assert _is_public_memory_entry("/workspace/memory/private/user_ryan.md", "private") is False
    assert _is_public_memory_entry("/workspace/memory/private/brief/item.md", "private/brief") is False
    assert _is_public_memory_entry("/workspace/memory/vault/VAULT.md", "vault") is False
    assert _is_public_memory_entry("/workspace/memory/unknown_root.md", "root") is False
    assert _is_public_memory_entry("/workspace/memory/other/foo.md", "other") is False
    # Path traversal and spoofed category must be rejected
    assert _is_public_memory_entry("/workspace/memory/public/../private/secret.md", "public") is False
    assert _is_public_memory_entry("/workspace/memory/private/secret.md", "public") is False


def test_public_only_filtering_across_modes_and_crowding(tmp_path, monkeypatch):
    """Verify public_only filters memory to public/crab_cavern, skips transcripts, and restricts channels to Crab Cavern."""
    import tools.transcript_index as ti

    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setenv("TRANSCRIPT_DISABLE_PROXY", "1")

    db_file = str(tmp_path / "public_only_test.db")
    mem_dir = tmp_path / "memory"
    (mem_dir / "public").mkdir(parents=True)
    (mem_dir / "crab_cavern").mkdir(parents=True)
    (mem_dir / "private").mkdir(parents=True)
    (mem_dir / "vault").mkdir(parents=True)

    (mem_dir / "public" / "shared_arch.md").write_text(
        "---\ntitle: Public Shared Architecture\n---\ncrab_protocol public architecture guide.\n"
    )
    (mem_dir / "crab_cavern" / "peer_agreement.md").write_text(
        "---\ntitle: Crab Cavern Peer Agreement\n---\ncrab_protocol shared consensus contract.\n"
    )
    # Create multiple private/vault docs to verify they don't crowd out public hits before [:limit]
    for i in range(30):
        (mem_dir / "private" / f"priv_{i}.md").write_text(
            f"---\ntitle: Private Secret {i}\n---\ncrab_protocol private homelab token {i} secret.\n"
        )
    (mem_dir / "vault" / "vault_secret.md").write_text(
        "---\ntitle: Vault Secret\n---\ncrab_protocol vault confidential strategy.\n"
    )
    (mem_dir / "root_unclassified.md").write_text(
        "---\ntitle: Unclassified Root\n---\ncrab_protocol unclassified root note.\n"
    )

    ch_file = tmp_path / "channel_history.json"
    ch_file.write_text(json.dumps({
        "1534452820995080192": [
            {
                "id": "2001",
                "channel_name": "lounge",
                "author": "Ryan",
                "timestamp": "2026-10-01 20:00:00",
                "content": "crab_protocol discussion in lounge shared channel",
            }
        ],
        "1534436119888793750": [
            {
                "id": "2002",
                "channel_name": "the-banana-stand",
                "author": "Amos",
                "timestamp": "2026-10-01 20:01:00",
                "content": "crab_protocol sync in the-banana-stand",
            }
        ],
        "1542081375287640084": [
            {
                "id": "2003",
                "channel_name": "zero-chat",
                "author": "Ryan",
                "timestamp": "2026-10-01 20:02:00",
                "content": "crab_protocol private home zero-chat message",
            }
        ],
    }))

    brain_dir = tmp_path / "brain"
    conv_dir = brain_dir / "conv_private_1" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    (conv_dir / "transcript.jsonl").write_text(
        json.dumps({
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-10-01T20:05:00Z",
            "content": "crab_protocol private home transcript turn",
        }) + "\n"
    )

    monkeypatch.setattr(ti, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(ti, "CHANNEL_HISTORY_PATH", str(ch_file))
    monkeypatch.setattr(ti, "BRAIN_DIR", str(brain_dir))

    indexer = TranscriptIndexer(db_file, use_proxy=False)
    try:
        stats = indexer.sync_all(force=True, embed=True, scope="all", depth="full")
        assert stats["memory_files_indexed"] == 34
        assert stats["channel_messages_indexed"] == 3
        assert stats["transcripts_indexed"] == 1

        # Unscoped search returns private, transcript, and home channel results
        res_unscoped = indexer.search("crab_protocol", target="all", mode="fts", limit=5, public_only=False)
        assert res_unscoped["public_only"] is False
        assert len(res_unscoped["transcripts"]) >= 1
        assert any(c["channel_id"] == "1542081375287640084" for c in res_unscoped["channel"])

        # Public-only across all modes strictly excludes private/vault/root, transcripts, and Home channels
        modes = ["fts", "hybrid"]
        if indexer.has_vec:
            modes.append("vector")
        for mode in modes:
            res_pub = indexer.search("crab_protocol", target="all", mode=mode, limit=2, public_only=True)
            assert res_pub["public_only"] is True
            assert res_pub["transcripts"] == []
            assert len(res_pub["memory"]) == 2
            mem_cats = {m["category"] for m in res_pub["memory"]}
            assert mem_cats <= {"public", "crab_cavern"}
            for m in res_pub["memory"]:
                assert "/private/" not in m["file_path"]
                assert "/vault/" not in m["file_path"]
                assert "root_unclassified" not in m["file_path"]

            assert len(res_pub["channel"]) == 2
            ch_ids = {c["channel_id"] for c in res_pub["channel"]}
            assert ch_ids == {"1534452820995080192", "1534436119888793750"}
            assert "1542081375287640084" not in ch_ids
    finally:
        indexer.close()


def test_public_only_auto_enforced_in_crab_cavern_env_and_cli(tmp_path, monkeypatch, capsys):
    """Verify DISCORD_CHANNEL_ID in CRAB_CAVERN_CHANNEL_IDS forces public_only even without flag, and --public-only CLI works."""
    import tools.transcript_index as ti

    monkeypatch.setenv("TRANSCRIPT_DISABLE_PROXY", "1")
    db_file = str(tmp_path / "env_enforce_test.db")
    mem_dir = tmp_path / "memory"
    (mem_dir / "public").mkdir(parents=True)
    (mem_dir / "private").mkdir(parents=True)
    (mem_dir / "public" / "pub_doc.md").write_text("---\ntitle: Pub\n---\ngalaxy_marker public fact.\n")
    (mem_dir / "private" / "priv_doc.md").write_text("---\ntitle: Priv\n---\ngalaxy_marker private secret.\n")

    ch_file = tmp_path / "channel_history.json"
    ch_file.write_text(json.dumps({
        "1534452820995080192": [
            {"id": "1", "channel_name": "lounge", "author": "Ryan", "timestamp": "2026-10-01 20:00:00", "content": "galaxy_marker lounge"}
        ],
        "1542081375287640084": [
            {"id": "2", "channel_name": "zero-chat", "author": "Ryan", "timestamp": "2026-10-01 20:00:00", "content": "galaxy_marker home"}
        ],
    }))

    brain_dir = tmp_path / "brain"
    conv_dir = brain_dir / "conv_1" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    (conv_dir / "transcript.jsonl").write_text(
        json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-10-01T20:00:00Z", "content": "galaxy_marker transcript"}) + "\n"
    )

    monkeypatch.setattr(ti, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(ti, "CHANNEL_HISTORY_PATH", str(ch_file))
    monkeypatch.setattr(ti, "BRAIN_DIR", str(brain_dir))
    monkeypatch.setattr(ti, "DB_PATH", db_file)

    indexer = TranscriptIndexer(db_file, use_proxy=False)
    indexer.sync_all(force=True, embed=False, scope="all")
    indexer.close()

    # Auto-enforced via Crab Cavern DISCORD_CHANNEL_ID even when public_only=False is passed
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1534452820995080192")
    indexer2 = TranscriptIndexer(db_file, use_proxy=False)
    try:
        res = indexer2.search("galaxy_marker", target="all", mode="fts", public_only=False)
        assert res["public_only"] is True
        assert [m["category"] for m in res["memory"]] == ["public"]
        assert res["transcripts"] == []
        assert [c["channel_id"] for c in res["channel"]] == ["1534452820995080192"]

        res_tr = indexer2.search("galaxy_marker", target="transcripts", mode="fts", public_only=False)
        assert res_tr["public_only"] is True
        assert res_tr["transcripts"] == []
    finally:
        indexer2.close()

    # CLI --public-only flag works even from Home / unset env
    capsys.readouterr()
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setattr(sys, "argv", ["transcript_index.py", "search", "galaxy_marker", "--mode", "fts", "--public-only", "--json"])
    ti.main()
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["public_only"] is True
    assert [m["category"] for m in payload["memory"]] == ["public"]
    assert payload["transcripts"] == []
    assert [c["channel_id"] for c in payload["channel"]] == ["1534452820995080192"]


def test_is_brief_intake_memory_entry():
    from tools.transcript_index import _is_brief_intake_memory_entry

    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/intake/gmail/msg1.md", "private/brief/intake/gmail") is True
    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/intake/note.md", "private/brief/intake") is True
    assert _is_brief_intake_memory_entry("memory/private/brief/intake/timer/t1.md", None) is True
    assert _is_brief_intake_memory_entry(r"private\brief\intake\discord\m1.md", "") is True
    assert _is_brief_intake_memory_entry("/workspace/memory/public/../private/brief/intake/sneaky.md", "public") is True
    assert _is_brief_intake_memory_entry("brief/intake/sub/item.md", None) is True
    assert _is_brief_intake_memory_entry("/workspace/memory/other/foo.md", "private/brief/intake/gmail") is True

    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/preferences.md", "private/brief") is False
    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/people.md", "private/brief") is False
    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/task/todo.md", "private/brief/task") is False
    assert _is_brief_intake_memory_entry("/workspace/memory/private/brief/intake_summary.md", "private/brief/intake_summary") is False
    assert _is_brief_intake_memory_entry("/workspace/memory/private/user_ryan.md", "private") is False
    assert _is_brief_intake_memory_entry("/workspace/memory/public/arch.md", "public") is False
    assert _is_brief_intake_memory_entry(None, None) is False


def test_exclude_brief_intake_filtering_across_modes_and_null_category(tmp_path, monkeypatch):
    """Verify exclude_brief_intake=True excludes private/brief/intake/* across modes while preserving preferences, task, null-category rows, and default searchability."""
    import tools.transcript_index as ti

    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setenv("TRANSCRIPT_DISABLE_PROXY", "1")

    db_file = str(tmp_path / "brief_intake_filter.db")
    mem_dir = tmp_path / "memory"
    (mem_dir / "private" / "brief" / "intake" / "gmail").mkdir(parents=True)
    (mem_dir / "private" / "brief" / "intake" / "timer").mkdir(parents=True)
    (mem_dir / "private" / "brief" / "task").mkdir(parents=True)
    (mem_dir / "public").mkdir(parents=True)

    # Create 30 brief intake files to verify crowding resistance
    for i in range(30):
        (mem_dir / "private" / "brief" / "intake" / "gmail" / f"email_{i}.md").write_text(
            f"---\ntitle: Brief Email {i}\n---\ncobalt_brief_marker untrusted gmail intake payload {i}.\n"
        )
    (mem_dir / "private" / "brief" / "intake" / "timer" / "timer_1.md").write_text(
        "---\ntitle: Brief Timer Note\n---\ncobalt_brief_marker timer intake log.\n"
    )

    # Allowed non-intake Brief files & standard memories
    (mem_dir / "private" / "brief" / "preferences.md").write_text(
        "---\ntitle: Brief Preferences\n---\ncobalt_brief_marker user brief preferences.\n"
    )
    (mem_dir / "private" / "brief" / "task" / "todo.md").write_text(
        "---\ntitle: Brief Task Todo\n---\ncobalt_brief_marker brief active task.\n"
    )
    (mem_dir / "private" / "user_note.md").write_text(
        "---\ntitle: Private User Note\n---\ncobalt_brief_marker private durable memory.\n"
    )
    (mem_dir / "public" / "shared_note.md").write_text(
        "---\ntitle: Public Shared Note\n---\ncobalt_brief_marker public durable note.\n"
    )

    monkeypatch.setattr(ti, "MEMORY_DIR", str(mem_dir))
    indexer = TranscriptIndexer(db_file, use_proxy=False)
    try:
        stats = indexer.sync_all(force=True, embed=True, scope="memory")
        assert stats["memory_files_indexed"] == 35

        # Insert an FTS row with NULL category to verify SQLite COALESCE NULL-safety
        null_fp = str(mem_dir / "private" / "null_cat_note.md")
        with indexer.con:
            indexer.con.execute(
                "INSERT INTO memory_fts (file_path, file_name, category, title, description, content) VALUES (?, ?, ?, ?, ?, ?)",
                (null_fp, "null_cat_note.md", None, "Null Category Note", "", "cobalt_brief_marker null category durable fact."),
            )

        # 1. Default search (exclude_brief_intake=False) still finds Brief intake notes on explicit demand
        res_default = indexer.search("cobalt_brief_marker", target="memory", mode="fts", limit=10)
        assert any("/brief/intake/" in m["file_path"] for m in res_default["memory"])
        res_explicit_intake = indexer.search("untrusted gmail intake payload", target="memory", mode="fts", limit=5)
        assert len(res_explicit_intake["memory"]) >= 1
        assert all("/brief/intake/" in m["file_path"] for m in res_explicit_intake["memory"])

        # 2. Filtered search (exclude_brief_intake=True) excludes brief/intake across all available modes
        modes = ["fts", "hybrid"]
        if indexer.has_vec:
            modes.append("vector")
        for mode in modes:
            res_filtered = indexer.search(
                "cobalt_brief_marker",
                target="memory",
                mode=mode,
                limit=5,
                exclude_brief_intake=True,
            )
            paths = [m["file_path"] for m in res_filtered["memory"]]
            assert len(paths) >= 4
            assert not any("/brief/intake/" in p for p in paths)
            assert str(mem_dir / "private" / "brief" / "preferences.md") in paths
            assert str(mem_dir / "private" / "brief" / "task" / "todo.md") in paths
            assert str(mem_dir / "private" / "user_note.md") in paths
            assert str(mem_dir / "public" / "shared_note.md") in paths
            if mode in ("fts", "hybrid"):
                assert null_fp in paths

        # 3. Combining public_only=True and exclude_brief_intake=True
        res_pub = indexer.search(
            "cobalt_brief_marker",
            target="memory",
            mode="fts",
            limit=5,
            public_only=True,
            exclude_brief_intake=True,
        )
        assert [m["file_path"] for m in res_pub["memory"]] == [str(mem_dir / "public" / "shared_note.md")]
    finally:
        indexer.close()


def test_is_vault_memory_entry_and_env_helpers(monkeypatch):
    from tools.transcript_index import (
        _get_vault_channel_id_str,
        _is_vault_memory_entry,
        _should_exclude_vault_env,
    )

    assert _get_vault_channel_id_str() == "1550577910757458015"

    assert _is_vault_memory_entry("/workspace/memory/vault/secret.md", "vault") is True
    assert _is_vault_memory_entry("/workspace/memory/vault/sub/item.md", "vault/sub") is True
    assert _is_vault_memory_entry("/workspace/memory/public/../vault/sneaky.md", "public") is True
    assert _is_vault_memory_entry("/workspace/memory/private/doc.md", "vault") is True
    assert _is_vault_memory_entry("memory/vault/note.md", None) is True
    assert _is_vault_memory_entry("vault/note.md", "") is True
    assert _is_vault_memory_entry(r"memory\vault\win.md", "") is True

    assert _is_vault_memory_entry("/workspace/memory/private/vault_notes.md", "private") is False
    assert _is_vault_memory_entry("/workspace/memory/public/arch.md", "public") is False
    assert _is_vault_memory_entry(None, None) is False

    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    assert _should_exclude_vault_env() is False
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "")
    assert _should_exclude_vault_env() is False
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1550577910757458015")
    assert _should_exclude_vault_env() is False
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1542081375287640084")
    assert _should_exclude_vault_env() is True
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1534452820995080192")
    assert _should_exclude_vault_env() is True


def test_vault_enclave_isolation_across_modes_and_channels(tmp_path, monkeypatch):
    """Verify #vault memory and #vault channel history are isolated to #vault (1550577910757458015) across FTS/vector/hybrid."""
    import tools.transcript_index as ti

    monkeypatch.setenv("TRANSCRIPT_DISABLE_PROXY", "1")
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)

    db_file = str(tmp_path / "vault_isolation_test.db")
    mem_dir = tmp_path / "memory"
    (mem_dir / "public").mkdir(parents=True)
    (mem_dir / "private").mkdir(parents=True)
    (mem_dir / "vault" / "sub").mkdir(parents=True)

    (mem_dir / "public" / "pub_note.md").write_text(
        "---\ntitle: Public Guide\n---\nobsidian_vault_marker public engineering guide.\n"
    )
    (mem_dir / "private" / "priv_note.md").write_text(
        "---\ntitle: Private Home Note\n---\nobsidian_vault_marker private home architecture note.\n"
    )
    (mem_dir / "vault" / "enclave_doc.md").write_text(
        "---\ntitle: Vault Enclave Secret\n---\nobsidian_vault_marker vault enclave secret credential.\n"
    )
    (mem_dir / "vault" / "sub" / "nested_doc.md").write_text(
        "---\ntitle: Nested Vault Doc\n---\nobsidian_vault_marker nested vault enclave strategy.\n"
    )

    ch_file = tmp_path / "channel_history.json"
    ch_file.write_text(json.dumps({
        "1550577910757458015": [
            {
                "id": "9001",
                "channel_name": "vault",
                "author": "Ryan",
                "timestamp": "2026-10-02 10:00:00",
                "content": "obsidian_vault_marker confidential discussion inside vault channel",
            }
        ],
        "1542081375287640084": [
            {
                "id": "9002",
                "channel_name": "zero-chat",
                "author": "Ryan",
                "timestamp": "2026-10-02 10:01:00",
                "content": "obsidian_vault_marker regular home discussion in zero-chat",
            }
        ],
        "1534452820995080192": [
            {
                "id": "9003",
                "channel_name": "lounge",
                "author": "Ryan",
                "timestamp": "2026-10-02 10:02:00",
                "content": "obsidian_vault_marker shared discussion in lounge",
            }
        ],
    }))

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir(parents=True)

    monkeypatch.setattr(ti, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(ti, "CHANNEL_HISTORY_PATH", str(ch_file))
    monkeypatch.setattr(ti, "BRAIN_DIR", str(brain_dir))
    monkeypatch.setattr(ti, "DB_PATH", db_file)

    indexer = TranscriptIndexer(db_file, use_proxy=False)
    try:
        stats = indexer.sync_all(force=True, embed=True, scope="all")
        assert stats["memory_files_indexed"] == 4
        assert stats["channel_messages_indexed"] == 3

        # Insert a NULL-category private FTS row to verify SQL COALESCE NULL-safety
        null_priv_fp = str(mem_dir / "private" / "null_cat_priv.md")
        with indexer.con:
            indexer.con.execute(
                "INSERT INTO memory_fts (file_path, file_name, category, title, description, content) VALUES (?, ?, ?, ?, ?, ?)",
                (null_priv_fp, "null_cat_priv.md", None, "Null Cat Private", "", "obsidian_vault_marker null category private note."),
            )

        modes = ["fts", "hybrid"]
        if indexer.has_vec:
            modes.append("vector")

        # 1. Non-vault Home channel (#zero-chat) must exclude vault memory and #vault channel history
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "1542081375287640084")
        for mode in modes:
            res_home = indexer.search("obsidian_vault_marker", target="all", mode=mode, limit=10)
            assert res_home["exclude_vault"] is True
            assert res_home["public_only"] is False
            mem_fps = [m["file_path"] for m in res_home["memory"]]
            assert str(mem_dir / "private" / "priv_note.md") in mem_fps
            assert str(mem_dir / "public" / "pub_note.md") in mem_fps
            assert not any("/vault/" in p for p in mem_fps)
            assert all(not (m.get("category") or "").startswith("vault") for m in res_home["memory"])
            if mode in ("fts", "hybrid"):
                assert null_priv_fp in mem_fps

            ch_ids = {str(c["channel_id"]) for c in res_home["channel"]}
            assert "1542081375287640084" in ch_ids
            assert "1550577910757458015" not in ch_ids

        # 2. #vault (1550577910757458015) continues to receive vault memory and #vault channel history
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "1550577910757458015")
        for mode in modes:
            res_vault = indexer.search("obsidian_vault_marker", target="all", mode=mode, limit=10)
            assert res_vault["exclude_vault"] is False
            assert res_vault["public_only"] is False
            mem_fps = [m["file_path"] for m in res_vault["memory"]]
            assert str(mem_dir / "vault" / "enclave_doc.md") in mem_fps
            assert str(mem_dir / "vault" / "sub" / "nested_doc.md") in mem_fps
            ch_ids = {str(c["channel_id"]) for c in res_vault["channel"]}
            assert "1550577910757458015" in ch_ids

        # 3. External Crab Cavern channel (#lounge) remains strictly public-only
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "1534452820995080192")
        for mode in modes:
            res_ext = indexer.search("obsidian_vault_marker", target="all", mode=mode, limit=10)
            assert res_ext["public_only"] is True
            assert res_ext["exclude_vault"] is True
            assert [m["file_path"] for m in res_ext["memory"]] == [str(mem_dir / "public" / "pub_note.md")]
            assert {str(c["channel_id"]) for c in res_ext["channel"]} == {"1534452820995080192"}
            assert res_ext["transcripts"] == []

        # 4. public_only=True overrides exclude_vault=False even when DISCORD_CHANNEL_ID is #vault
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "1550577910757458015")
        res_override = indexer.search(
            "obsidian_vault_marker", target="all", mode="fts", limit=10, public_only=True, exclude_vault=False
        )
        assert res_override["public_only"] is True
        assert res_override["exclude_vault"] is True
        assert [m["file_path"] for m in res_override["memory"]] == [str(mem_dir / "public" / "pub_note.md")]
        assert "1550577910757458015" not in {str(c["channel_id"]) for c in res_override["channel"]}
    finally:
        indexer.close()


def test_vault_exclusion_prevents_crowding_fts(tmp_path, monkeypatch):
    """Verify many vault docs and #vault messages do not crowd out non-vault hits when exclude_vault=True."""
    import tools.transcript_index as ti

    monkeypatch.setenv("TRANSCRIPT_DISABLE_PROXY", "1")
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1542081375287640084")

    db_file = str(tmp_path / "vault_crowding_test.db")
    mem_dir = tmp_path / "memory"
    (mem_dir / "vault").mkdir(parents=True)
    (mem_dir / "private").mkdir(parents=True)

    for i in range(30):
        (mem_dir / "vault" / f"vault_{i}.md").write_text(
            f"---\ntitle: Vault Entry {i}\n---\ncrowd_vault_marker repeated enclave token {i}.\n"
        )
    (mem_dir / "private" / "allowed_home.md").write_text(
        "---\ntitle: Allowed Home Note\n---\ncrowd_vault_marker home note.\n"
    )

    ch_file = tmp_path / "channel_history.json"
    ch_file.write_text(json.dumps({
        "1550577910757458015": [
            {
                "id": f"v{i}",
                "channel_name": "vault",
                "author": "Ryan",
                "timestamp": "2026-10-02 10:00:00",
                "content": f"crowd_vault_marker vault msg {i}",
            }
            for i in range(30)
        ],
        "1542081375287640084": [
            {
                "id": "h1",
                "channel_name": "zero-chat",
                "author": "Ryan",
                "timestamp": "2026-10-02 10:05:00",
                "content": "crowd_vault_marker zero-chat message",
            }
        ],
    }))

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir(parents=True)

    monkeypatch.setattr(ti, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(ti, "CHANNEL_HISTORY_PATH", str(ch_file))
    monkeypatch.setattr(ti, "BRAIN_DIR", str(brain_dir))
    monkeypatch.setattr(ti, "DB_PATH", db_file)

    indexer = TranscriptIndexer(db_file, use_proxy=False)
    try:
        indexer.sync_all(force=True, embed=False, scope="all")
        res = indexer.search("crowd_vault_marker", target="all", mode="fts", limit=2)
        assert [m["file_path"] for m in res["memory"]] == [str(mem_dir / "private" / "allowed_home.md")]
        assert [str(c["channel_id"]) for c in res["channel"]] == ["1542081375287640084"]
    finally:
        indexer.close()




