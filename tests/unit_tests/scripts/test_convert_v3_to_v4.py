"""Tests for the standalone v3-to-v4 dataset converter."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPT_PATH = Path(__file__).parents[3] / "scripts" / "convert_v3_to_v4.py"


def _load_converter() -> ModuleType:
    """Load the standalone converter as a module for focused unit tests."""
    spec = importlib.util.spec_from_file_location("convert_v3_to_v4", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


converter = _load_converter()


def _make_dataset(tmp_path: Path, attributes: str, suffix: str = "yaml") -> Path:
    """Create the minimum storage dataset accepted by the converter."""
    dataset = tmp_path / "v3"
    dataset.mkdir()
    (dataset / "system.yaml").write_text("{}\n", encoding="utf-8")
    technology = (
        dataset / "set_technologies" / "set_storage_technologies" / "test_storage"
    )
    technology.mkdir(parents=True)
    (technology / f"attributes.{suffix}").write_text(attributes, encoding="utf-8")
    return dataset


CURRENT_YAML = """capacity_addition_min_energy:
  default_value: 0.0
  unit: MWh
capacity_addition_unbounded:
  default_value: 2.5
  unit: MW
# Keep this comment with the following attribute.
flow_storage_inflow:
  default_value: 0.0
  unit: MW
"""


def test_convert_mapping_yaml_preserves_source_and_unrelated_files(tmp_path: Path):
    """Current YAML gains the energy field without changing its source."""
    source = _make_dataset(tmp_path, CURRENT_YAML)
    unrelated = source / "unchanged.csv"
    unrelated.write_bytes(b"node,value\r\nA,1\r\n")
    source_attributes = next(source.rglob("attributes.yaml"))
    original_attributes = source_attributes.read_bytes()
    destination = tmp_path / "v4"

    plan = converter.convert_dataset(source, destination)

    converted = next(destination.rglob("attributes.yaml")).read_text(encoding="utf-8")
    assert plan.storage_count == 1
    assert len(plan.edits) == 1
    assert plan.compatible_count == 0
    assert source_attributes.read_bytes() == original_attributes
    assert (destination / "unchanged.csv").read_bytes() == unrelated.read_bytes()
    assert converted.index("capacity_addition_unbounded_energy:") < converted.index(
        "# Keep this comment"
    )
    data = yaml.safe_load(converted)
    assert data["capacity_addition_unbounded_energy"] == {
        "default_value": 2.5,
        "unit": "MWh",
    }


@pytest.mark.parametrize(
    "attributes",
    [
        """- capacity_addition_min_energy:
    default_value: 0
    unit: GWh
- capacity_addition_unbounded:
    default_value: 3
    unit: GW
""",
        """- capacity_addition_min_energy:
  - default_value: 0
  - unit: GWh
- capacity_addition_unbounded:
  - default_value: 3
  - unit: GW
""",
    ],
)
def test_convert_legacy_yaml_list_forms(tmp_path: Path, attributes: str):
    """Both deprecated YAML list representations remain usable."""
    source = _make_dataset(tmp_path, attributes, suffix="yml")
    destination = tmp_path / "v4"

    converter.convert_dataset(source, destination)

    converted = yaml.safe_load(next(destination.rglob("attributes.yml")).read_text())
    normalized = converter._normalize_attributes(converted, Path("attributes.yml"))
    assert normalized["capacity_addition_unbounded_energy"] == {
        "default_value": 3,
        "unit": "GWh",
    }
    assert isinstance(converted, list)


@pytest.mark.parametrize("outer_list", [False, True])
def test_convert_json_formats(tmp_path: Path, outer_list: bool):
    """Current and deprecated JSON structures are converted."""
    attributes = {
        "capacity_addition_max_energy": {"default_value": 8, "unit": "kWh"},
        "capacity_addition_unbounded": {"default_value": 4, "unit": "kW"},
    }
    data: object = (
        [{key: value} for key, value in attributes.items()]
        if outer_list
        else attributes
    )
    source = _make_dataset(tmp_path, json.dumps(data), suffix="json")
    destination = tmp_path / "v4"

    converter.convert_dataset(source, destination)

    converted = json.loads(next(destination.rglob("attributes.json")).read_text())
    normalized = converter._normalize_attributes(converted, Path("attributes.json"))
    assert normalized["capacity_addition_unbounded_energy"] == {
        "default_value": 4,
        "unit": "kWh",
    }
    assert isinstance(converted, list) is outer_list


def test_existing_energy_attribute_is_validated_and_preserved(tmp_path: Path):
    """An already-compatible storage file is copied without rewriting."""
    attributes = (
        CURRENT_YAML
        + "capacity_addition_unbounded_energy:\n"
        + "  default_value: 7\n"
        + "  unit: MWh\n"
    )
    source = _make_dataset(tmp_path, attributes)
    destination = tmp_path / "v4"

    plan = converter.convert_dataset(source, destination)

    assert not plan.edits
    assert plan.compatible_count == 1
    assert next(destination.rglob("attributes.yaml")).read_text() == attributes


def test_invalid_existing_energy_attribute_fails_preflight(tmp_path: Path):
    """An existing energy attribute must contain both required fields."""
    attributes = CURRENT_YAML + "capacity_addition_unbounded_energy:\n  unit: MWh\n"
    source = _make_dataset(tmp_path, attributes)
    destination = tmp_path / "v4"

    with pytest.raises(converter.ConversionError, match="missing 'default_value'"):
        converter.convert_dataset(source, destination)

    assert not destination.exists()


def test_dataset_without_storage_is_copied_unchanged(tmp_path: Path):
    """A dataset with no storage technologies remains a valid no-op copy."""
    source = tmp_path / "v3"
    source.mkdir()
    (source / "system.yaml").write_text("{}\n", encoding="utf-8")
    (source / "data.csv").write_bytes(b"a,b\n1,2\n")
    destination = tmp_path / "v4"

    plan = converter.convert_dataset(source, destination)

    assert plan.storage_count == 0
    assert not plan.edits
    assert (destination / "data.csv").read_bytes() == (source / "data.csv").read_bytes()


@pytest.mark.parametrize(
    ("attributes", "message"),
    [
        (
            """capacity_addition_min_energy:
  default_value: 0
  unit: GWh
""",
            "missing required 'capacity_addition_unbounded'",
        ),
        (
            """capacity_addition_unbounded:
  default_value: 1
  unit: GW
""",
            "cannot infer an energy unit",
        ),
        (
            """capacity_addition_min_energy:
  default_value: 0
  unit: GWh
capacity_addition_unbounded:
  default_value: not-a-number
  unit: GW
""",
            "must be a numeric scalar",
        ),
    ],
)
def test_preflight_failure_does_not_create_destination(
    tmp_path: Path, attributes: str, message: str
):
    """Invalid inputs fail before any destination is created."""
    source = _make_dataset(tmp_path, attributes)
    destination = tmp_path / "v4"

    with pytest.raises(converter.ConversionError, match=message):
        converter.convert_dataset(source, destination)

    assert not destination.exists()
    assert not list(tmp_path.glob(".v4.conversion-*"))


def test_ambiguous_attribute_files_fail_preflight(tmp_path: Path):
    """A storage technology cannot select between multiple attribute files."""
    source = _make_dataset(tmp_path, CURRENT_YAML)
    next(source.rglob("attributes.yaml")).with_suffix(".json").write_text("{}")
    destination = tmp_path / "v4"

    with pytest.raises(converter.ConversionError, match="exactly one attribute file"):
        converter.convert_dataset(source, destination)

    assert not destination.exists()


def test_cli_exit_codes_and_summary(tmp_path: Path):
    """The CLI distinguishes usage, conversion failure, and success."""
    usage = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)], capture_output=True, text=True, check=False
    )
    assert usage.returncode == 2

    missing = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            str(tmp_path / "missing"),
            str(tmp_path / "v4"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert "Source dataset is not a directory" in missing.stderr

    source = _make_dataset(tmp_path, CURRENT_YAML)
    success = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(source), str(tmp_path / "v4")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert success.returncode == 0
    assert "Converted 1 storage technology(s); already compatible: 0." in success.stdout
