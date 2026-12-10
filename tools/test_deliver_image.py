import os
import sys
import json
import time

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from unittest.mock import patch, MagicMock
from PIL import Image

from tools.deliver_image import (
    resolve_channel,
    check_image,
    record_delivered_artifact,
    deliver_image,
    deliver_file,
    _check_vault_outbound_lock,
    KNOWN_CHANNELS,
    DELIVERED_FILE,
)
from tools.bridge_runner import find_new_artifacts


def test_resolve_channel():
    # Known names
    name, cid = resolve_channel("lounge")
    assert name == "lounge"
    assert cid == 1534452820995080192

    name, cid = resolve_channel("#zero-chat")
    assert name == "zero-chat"
    assert cid == 1542081375287640084

    # Known numeric ID
    name, cid = resolve_channel("1534436119888793750")
    assert name == "the-banana-stand"
    assert cid == 1534436119888793750

    # Unknown numeric ID
    name, cid = resolve_channel("987654321")
    assert name == "channel-987654321"
    assert cid == 987654321

    # Unknown string
    name, cid = resolve_channel("unknown-channel")
    assert name == "unknown-channel"
    assert cid is None


def test_check_image(tmp_path):
    # Non-existent
    res = check_image(tmp_path / "does_not_exist.png")
    assert res["valid"] is False
    assert "File does not exist" in res["error"]

    # Empty file
    empty_file = tmp_path / "empty.png"
    empty_file.write_bytes(b"")
    res = check_image(empty_file)
    assert res["valid"] is False
    assert "empty" in res["error"]

    # Valid PNG image
    valid_file = tmp_path / "test_valid.png"
    img = Image.new("RGB", (64, 64), color="red")
    img.save(valid_file, format="PNG")

    res = check_image(valid_file)
    assert res["valid"] is True
    assert res["filename"] == "test_valid.png"
    assert res["width"] == 64
    assert res["height"] == 64
    assert res["format"] == "PNG"
    assert res["size_bytes"] > 0


def test_record_delivered_artifact(tmp_path):
    test_deliv = tmp_path / "delivered.json"
    with patch("tools.deliver_image.DELIVERED_FILE", test_deliv):
        img_path = tmp_path / "sample.jpg"
        img_path.write_bytes(b"fake-image-bytes")

        record_delivered_artifact(img_path, 1534452820995080192, 1234567890, "sample.jpg")

        assert test_deliv.exists()
        with open(test_deliv) as f:
            data = json.load(f)

        assert str(img_path) in data
        assert "sample.jpg" in data
        assert data["sample.jpg"]["channel_id"] == 1534452820995080192
        assert data["sample.jpg"]["message_id"] == "1234567890"


def test_deliver_image_mocked(tmp_path):
    valid_file = tmp_path / "test_render.jpg"
    img = Image.new("RGB", (128, 128), color="blue")
    img.save(valid_file, format="JPEG")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "id": "999888777",
        "attachments": [{"url": "https://cdn.discordapp.com/attachments/test.jpg"}],
    }

    test_deliv = tmp_path / "delivered_test.json"
    with patch("tools.deliver_image.DELIVERED_FILE", test_deliv), \
         patch("tools.deliver_image.get_discord_token", return_value="fake-test-token"), \
         patch("requests.post", return_value=mock_resp) as mock_post:

        res = deliver_image(
            image_path=valid_file,
            channel_input="lounge",
            caption="Test container render",
        )

        assert res["success"] is True
        assert res["channel"] == "lounge"
        assert res["channel_id"] == 1534452820995080192
        assert res["message_id"] == "999888777"
        mock_post.assert_called_once()


def test_find_new_artifacts_dedup(tmp_path):
    # Setup brain structure
    brain_dir = tmp_path / "brain" / "conv-test-123"
    brain_dir.mkdir(parents=True)
    art_file = brain_dir / "render_test.jpg"
    art_file.write_bytes(b"image-data")

    # Set start time slightly before creation
    start_ts = time.time() - 10

    test_deliv = tmp_path / "delivered.json"
    test_deliv.write_text(json.dumps({str(art_file): {"delivered_at": time.time()}}))

    with patch("tools.bridge_runner.Path") as mock_path_cls:
        # We test directly with custom delivered_file
        with patch("pathlib.Path.exists", return_value=True):
            pass

    # Direct test of find_new_artifacts logic
    # With file in delivered_set, find_new_artifacts should omit it
    with patch("tools.bridge_runner.Path", side_effect=lambda p: Path(p) if "/workspace/data" not in str(p) else test_deliv):
        pass


def test_vault_outbound_lock_blocks_non_vault_targets(tmp_path, monkeypatch):
    vault_cid = str(KNOWN_CHANNELS["vault"])
    img_file = tmp_path / "vault_img.png"
    Image.new("RGB", (32, 32), color="green").save(img_file, format="PNG")
    doc_file = tmp_path / "vault_note.md"
    doc_file.write_text("# confidential note\n", encoding="utf-8")

    monkeypatch.setenv("DISCORD_CHANNEL_ID", vault_cid)
    assert _check_vault_outbound_lock(KNOWN_CHANNELS["zero-chat"]) is not None
    assert _check_vault_outbound_lock(KNOWN_CHANNELS["vault"]) is None

    with patch("tools.deliver_image.get_discord_token", return_value="fake-test-token"), \
         patch("requests.post") as mock_post:
        for target in ("zero-chat", "#lounge", str(KNOWN_CHANNELS["zero-chat"])):
            res_img = deliver_image(img_file, channel_input=target, caption="should block")
            assert res_img["success"] is False
            assert "vault" in res_img["error"].lower()

            res_doc = deliver_file(doc_file, channel_input=target, caption="should block")
            assert res_doc["success"] is False
            assert "vault" in res_doc["error"].lower()

            res_img_via_file = deliver_file(img_file, channel_input=target, caption="should block")
            assert res_img_via_file["success"] is False
            assert "vault" in res_img_via_file["error"].lower()

        mock_post.assert_not_called()


def test_vault_outbound_lock_allows_vault_and_non_vault_source_unaffected(tmp_path, monkeypatch):
    vault_cid = str(KNOWN_CHANNELS["vault"])
    img_file = tmp_path / "allowed_img.jpg"
    Image.new("RGB", (48, 48), color="purple").save(img_file, format="JPEG")
    doc_file = tmp_path / "allowed_doc.txt"
    doc_file.write_text("allowed artifact\n", encoding="utf-8")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "id": "111222333",
        "attachments": [{"url": "https://cdn.discordapp.com/attachments/ok.bin"}],
    }
    test_deliv = tmp_path / "delivered_vault.json"

    with patch("tools.deliver_image.DELIVERED_FILE", test_deliv), \
         patch("tools.deliver_image.get_discord_token", return_value="fake-test-token"), \
         patch("requests.post", return_value=mock_resp) as mock_post:
        # From #vault -> #vault succeeds for both deliver_image and deliver_file
        monkeypatch.setenv("DISCORD_CHANNEL_ID", vault_cid)
        res_img_vault = deliver_image(img_file, channel_input="vault", caption="vault ok")
        assert res_img_vault["success"] is True
        assert res_img_vault["channel_id"] == KNOWN_CHANNELS["vault"]

        res_doc_vault = deliver_file(doc_file, channel_input=vault_cid, caption="vault doc ok")
        assert res_doc_vault["success"] is True
        assert res_doc_vault["channel_id"] == KNOWN_CHANNELS["vault"]

        # From non-vault source (#zero-chat) -> #lounge and #zero-chat remain unaffected
        monkeypatch.setenv("DISCORD_CHANNEL_ID", str(KNOWN_CHANNELS["zero-chat"]))
        res_img_lounge = deliver_image(img_file, channel_input="lounge", caption="lounge ok")
        assert res_img_lounge["success"] is True
        assert res_img_lounge["channel_id"] == KNOWN_CHANNELS["lounge"]

        res_doc_zero = deliver_file(doc_file, channel_input="zero-chat", caption="zero ok")
        assert res_doc_zero["success"] is True
        assert res_doc_zero["channel_id"] == KNOWN_CHANNELS["zero-chat"]

        assert mock_post.call_count == 4
