"""Route files fail loudly."""

from __future__ import annotations

from pathlib import Path

import pytest

from switchyard.config import ConfigError, load_config


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "routes.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_routes_load_and_paths_resolve(tmp_path: Path) -> None:
    (tmp_path / "schema.json").write_text('{"type": "object"}', encoding="utf-8")
    config = load_config(
        write(
            tmp_path,
            """
            database: state/switchyard.db
            secret_env: MY_SECRET
            routes:
              - id: push-to-sink
                event: push
                destination: http://sink.test/hook
                transform:
                  repo: payload.repository.full_name
                assay:
                  url: http://assay.test/assay
                  schema_path: schema.json
                  fail_on: error
                retries: 2
            """,
        )
    )
    route = config.routes[0]
    assert config.database == tmp_path / "state" / "switchyard.db"
    assert config.secret_env == "MY_SECRET"
    assert route.assay is not None and route.assay.schema_ == {"type": "object"}
    assert route.retries == 2


def test_duplicate_route_ids_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unique"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: same
                    destination: http://a.test/
                  - id: same
                    destination: http://b.test/
                """,
            )
        )


def test_bad_retry_count_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="retries"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    retries: 99
                """,
            )
        )


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="destinaton"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destinaton: http://a.test/
                """,
            )
        )


def test_assay_without_a_schema_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="schema"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                """,
            )
        )


def test_missing_schema_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read schema"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                      schema_path: nope.json
                """,
            )
        )


def test_invalid_yaml_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "routes: [unclosed"))


def test_inline_schema_is_kept(tmp_path: Path) -> None:
    config = load_config(
        write(
            tmp_path,
            """
            routes:
              - id: r
                destination: http://a.test/
                assay:
                  url: http://assay.test/assay
                  schema:
                    type: object
            """,
        )
    )
    assert config.routes[0].assay is not None
    assert config.routes[0].assay.schema_ == {"type": "object"}


def test_empty_inline_schema_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must not be empty"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                      schema: {}
                """,
            )
        )


def test_schema_and_schema_path_together_are_rejected(tmp_path: Path) -> None:
    (tmp_path / "schema.json").write_text('{"type": "object"}', encoding="utf-8")
    with pytest.raises(ConfigError, match="not both"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                      schema: {type: object}
                      schema_path: schema.json
                """,
            )
        )


def test_transform_expressions_are_checked_at_load(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="dotted path"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    transform:
                      repo: payload..full_name
                """,
            )
        )


def test_headers_expand_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEST_TOKEN", "secret-value")
    config = load_config(
        write(
            tmp_path,
            """
            routes:
              - id: r
                destination: http://a.test/
                headers:
                  Authorization: Bearer ${DEST_TOKEN}
                  X-Source: assay
            """,
        )
    )
    assert config.routes[0].headers == {
        "Authorization": "Bearer secret-value",
        "X-Source": "assay",
    }


def test_missing_header_environment_variable_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="DEST_TOKEN"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    headers:
                      Authorization: Bearer ${DEST_TOKEN}
                """,
            )
        )


def test_expanded_header_newlines_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEST_TOKEN", "bad\nvalue")
    with pytest.raises(ConfigError, match="control character"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    headers:
                      Authorization: Bearer ${DEST_TOKEN}
                """,
            )
        )


def test_expanded_header_unicode_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEST_TOKEN", "caf\u00e9")
    with pytest.raises(ConfigError, match="ASCII"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    headers:
                      Authorization: Bearer ${DEST_TOKEN}
                """,
            )
        )


def test_destination_must_be_an_http_url(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid routes"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://[::1
                """,
            )
        )


def test_assay_url_must_be_an_http_url(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid routes"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: file:///etc/passwd
                      schema: {type: object}
                """,
            )
        )


def test_schema_path_must_be_a_valid_self_contained_schema(tmp_path: Path) -> None:
    (tmp_path / "schema.json").write_text('{"type": "banana"}', encoding="utf-8")
    with pytest.raises(ConfigError, match="Draft 2020-12"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                      schema_path: schema.json
                """,
            )
        )


def test_schema_path_external_refs_are_rejected(tmp_path: Path) -> None:
    (tmp_path / "schema.json").write_text('{"$ref": "other.json#/$defs/thing"}', encoding="utf-8")
    with pytest.raises(ConfigError, match="external reference"):
        load_config(
            write(
                tmp_path,
                """
                routes:
                  - id: r
                    destination: http://a.test/
                    assay:
                      url: http://assay.test/assay
                      schema_path: schema.json
                """,
            )
        )
