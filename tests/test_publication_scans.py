from tools import check_docs, check_privacy, scan_secrets


def _join(*parts: str) -> str:
    return "".join(parts)


def test_privacy_scan_detects_confined_content_without_embedding_it():
    for marker in (
        _join("op", "us"),
        _join("hand", "offgate"),
        _join("hand", "off-gate"),
        _join("hand", "off gate"),
        _join("est", "ate"),
        _join("clone the private rep", "ository"),
    ):
        findings = check_privacy.findings_for(
            check_privacy.ROOT / "synthetic.py", f"value = {marker!r}\n"
        )
        assert any("confined marker" in finding for finding in findings)


def test_privacy_scan_detects_legacy_path_marker():
    path = check_privacy.ROOT / _join("h", "ub") / "synthetic.py"
    findings = check_privacy.findings_for(path, "value = 1\n")
    assert any("path marker" in finding for finding in findings)


def test_privacy_scan_allows_reserved_example_domains_only():
    clean = check_privacy.findings_for(check_privacy.ROOT / "synthetic.py", "person@example.test\n")
    assert clean == []
    address = "person@" + "company" + ".example"
    findings = check_privacy.findings_for(check_privacy.ROOT / "synthetic.py", address)
    assert any("non-public email domain" in finding for finding in findings)


def test_secret_scan_patterns_detect_synthetic_token_shapes():
    github_token = _join("gh", "p", "_") + "a" * 30
    private_key = "-----BEGIN " + "PRIVATE KEY-----"
    assert scan_secrets.PATTERNS["GitHub token"].search(github_token)
    assert scan_secrets.PATTERNS["private key"].search(private_key)


def test_secret_scan_ignores_documented_placeholders():
    assert not scan_secrets.PATTERNS["GitHub token"].search("<github-token>")
    assert not scan_secrets.PATTERNS["private key"].search("private key placeholder")


def test_documentation_link_check_finds_only_broken_relative_links(tmp_path):
    (tmp_path / "exists.md").write_text("# Present\n", encoding="utf-8")
    document = tmp_path / "guide.md"
    document.write_text(
        "[valid](exists.md)\n[external](https://example.test/docs)\n[missing](missing.md)\n",
        encoding="utf-8",
    )
    broken = check_docs.broken_links(document)
    assert len(broken) == 1
    assert "missing.md" in broken[0]
