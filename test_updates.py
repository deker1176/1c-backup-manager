"""Regression tests for GitHub Releases updater; never require Internet access."""
from dataclasses import replace
import io
import hashlib
from pathlib import Path
import pytest

import app_updates as updates


def make_release(version="5.6.0", data=b"future release"):
    return {
        "tag_name": "v" + version,
        "prerelease": False,
        "draft": False,
        "body": "Fixed bugs",
        "html_url": f"https://github.com/{updates.REPOSITORY}/releases/tag/v{version}",
        "assets": [{
            "name": updates.RELEASE_EXE,
            "browser_download_url": (
                f"https://github.com/{updates.REPOSITORY}/releases/download/"
                f"v{version}/{updates.RELEASE_EXE}"
            ),
            "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        }],
    }


@pytest.mark.parametrize("version,expected", [
    ("5.5", (5, 5, 0)),
    ("v5.6.0", (5, 6, 0)),
    ("10.0.12", (10, 0, 12)),
])
def test_version_number(version, expected):
    assert updates.version_tuple(version) == expected


def test_new_release_and_no_downgrades():
    data = b"example"
    release = make_release("5.6.0", data)
    new = updates.parse_release(release, "5.5")
    assert new.version == "5.6.0"
    assert new.sha256 == hashlib.sha256(data).hexdigest()
    assert updates.parse_release(release, "5.6.0") is None
    assert updates.parse_release(release, "6.0.0") is None


def test_reject_prerelease_and_tampered_asset():
    release = make_release()
    release["prerelease"] = True
    assert updates.parse_release(release, "5.5.0") is None
    release["prerelease"] = False
    release["assets"][0]["browser_download_url"] = "https://example.org/1CBackupManager.exe"
    with pytest.raises(ValueError, match="адрес"):
        updates.parse_release(release, "5.5.0")


def test_reject_asset_without_digest(monkeypatch):
    release = make_release()
    release["assets"][0].pop("digest")
    with pytest.raises(ValueError, match="SHA-256"):
        updates.parse_release(release, "5.5.0")


def test_fallback_sha_from_release_sums(monkeypatch):
    data = b"release binary"
    release = make_release(data=data)
    release["assets"][0].pop("digest")
    release["assets"].append({
        "name": "SHA256SUMS.txt",
        "browser_download_url": (
            "https://github.com/deker1176/1c-backup-manager/releases/download/v5.6.0/SHA256SUMS.txt"
        )
    })
    correct = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(updates, "_read_limited",
                        lambda url, limit=1024 * 1024: ("\ufeff" + correct + "  1CBackupManager.exe\n").encode())
    assert updates.parse_release(release, "5.5.0").sha256 == correct


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_download_sha256_and_length(monkeypatch, tmp_path):
    payload = b"MZ" + b"x" * 100
    info = updates.parse_release(make_release(data=payload), "5.5.0")
    monkeypatch.setattr(updates, "urlopen", lambda req, timeout: FakeResponse(payload))
    dest_dir = tmp_path / "stage"
    monkeypatch.setattr(updates.tempfile, "mkdtemp", lambda prefix: str(dest_dir))
    dest_dir.mkdir()
    target = updates.download_update(info)
    assert target.read_bytes() == payload


def test_corrupt_download_deleted(monkeypatch, tmp_path):
    info = updates.parse_release(make_release(data=b"MZ good"), "5.5.0")
    monkeypatch.setattr(updates, "urlopen", lambda req, timeout: FakeResponse(b"MZ bad!"))
    dest_dir = tmp_path / "stage2"
    monkeypatch.setattr(updates.tempfile, "mkdtemp", lambda prefix: str(dest_dir))
    dest_dir.mkdir()
    with pytest.raises(ValueError, match="SHA-256"):
        updates.download_update(info)
    assert not dest_dir.exists()


def test_no_source_install(monkeypatch, tmp_path):
    monkeypatch.setattr(updates.sys, "frozen", False, raising=False)
    fake = replace(updates.parse_release(make_release(), "5.5.0"), version="5.6.0")
    with pytest.raises(RuntimeError, match="Windows EXE"):
        updates.launch_updater(tmp_path / "missing.exe", fake)
