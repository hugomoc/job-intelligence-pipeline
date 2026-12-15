from src.config_loader import load_searches, load_sources, load_yaml


def test_disabled_ingestion_routes() -> None:
    routes = load_yaml("sources.yml")["sources"]
    enabled = load_sources()
    # Routes naming their own credentials read the secondary mailbox.
    secondary = [r for r in routes if "username_env" in r]
    assert len(secondary) == 8
    assert len({(r["username_env"], r["password_env"]) for r in secondary}) == 1
    assert all(r["enabled"] is False for r in secondary)
    assert [r["enabled"] for r in routes if r["source_id"] == "jobot"] == [False]
    # Every other route stays enabled and reads the primary mailbox.
    assert all("username_env" not in r for r in enabled)
    assert sorted(r["source_id"] for r in enabled) == sorted(
        r["source_id"] for r in routes if "username_env" not in r and r["source_id"] != "jobot")
    assert len(enabled) == 16


def main() -> None:
    test_disabled_ingestion_routes()
    sources = load_sources()
    defaults, searches = load_searches()

    print("Enabled sources:")
    for source in sources:
        assert source.get("source_id")
        assert source.get("source_name")
        assert source.get("mailbox_folder")

        print(
            f"- {source['source_name']} "
            f"({source['mailbox_folder']})"
        )

    print("\nDefaults:")
    print(defaults)

    print("\nEnabled searches:")
    for search in searches:
        print(
            f"- {search['search_id']}: "
            f"{search['title']} — {search['location']}"
        )


if __name__ == "__main__":
    main()


def test_config():
    main()
