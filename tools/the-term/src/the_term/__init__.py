"""the_term — a local, RAG-aware terminal agent powered by Ollama."""

__version__ = "0.1.0"


def main() -> int:
    from .cli import main as _main
    return _main()
