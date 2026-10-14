"""The demo daemon for the UX reviewer (P5a Task 6). The seeding lives in the
product (`switchboard.improve.demo`: the daemon runs it too); this is the
test-side entry point: `uv run python -m tests.e2e.p5a_demo_server --state DIR
--port N`, with a `seed_demo` re-export for scenarios."""

from switchboard.improve.demo import main, seed_demo

__all__ = ["main", "seed_demo"]

if __name__ == "__main__":
    main()
