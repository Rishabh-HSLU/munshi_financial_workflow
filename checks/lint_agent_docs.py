"""Keep the project map and runtime prerequisites visible in AGENTS.md."""

from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    guide = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert len(guide.splitlines()) <= 50, "Keep AGENTS.md to 50 lines or fewer"
    _, separator, remainder = guide.partition("```text\n")
    tree, closing_fence, _ = remainder.partition("\n```")
    assert separator and closing_fence, "Keep the folder map in a fenced text block"
    for directory in ("api", "export"):
        assert any(f"{directory}/" in line and "planned, empty" in line for line in tree.splitlines())
    for requirement in ("Python 3.13+", "uv", "pdftotext", "pdftoppm",
                        "AI_BASE_URL", "reads environment variables", "does not auto-load `.env`"):
        assert requirement in guide, f"AGENTS.md must document {requirement}"
    print("AGENTS.md map and tooling sensor: OK")


if __name__ == "__main__":
    main()
