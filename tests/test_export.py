"""Unit tests for forgelm.export module."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from forgelm.export import (
    GGUF_SIDECAR_SUFFIX,
    SUPPORTED_FORMATS,
    SUPPORTED_QUANTS,
    ExportResult,
    _sha256_file,
    _update_integrity_manifest,
    _write_sha256_sidecar,
    export_model,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestConstants:
    def test_gguf_in_formats(self):
        assert "gguf" in SUPPORTED_FORMATS

    def test_quants_present(self):
        for q in ("q2_k", "q3_k_m", "q4_k_m", "q5_k_m", "q8_0", "f16"):
            assert q in SUPPORTED_QUANTS

    def test_export_result_dataclass(self):
        r = ExportResult(success=True, output_path="/out.gguf", quant="q4_k_m")
        assert r.success is True
        assert r.sha256 is None
        assert r.error is None


# ---------------------------------------------------------------------------
# _sha256_file
# ---------------------------------------------------------------------------


class TestSha256File:
    def test_correct_digest(self, tmp_path):
        p = tmp_path / "test.bin"
        p.write_bytes(b"hello world")
        expected = hashlib.sha256(b"hello world").hexdigest()
        assert _sha256_file(str(p)) == expected

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.bin"
        p.write_bytes(b"")
        expected = hashlib.sha256(b"").hexdigest()
        assert _sha256_file(str(p)) == expected

    def test_large_file_consistent(self, tmp_path):
        data = b"X" * (200 * 1024)  # 200 KB — forces chunked read
        p = tmp_path / "large.bin"
        p.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest()
        assert _sha256_file(str(p)) == expected


# ---------------------------------------------------------------------------
# _update_integrity_manifest
# ---------------------------------------------------------------------------


class TestSha256Sidecar:
    """`forgelm export` writes `<gguf>.sha256`, the file `forgelm verify-gguf` looks for (#84)."""

    @staticmethod
    def _gguf(tmp_path, name="model.gguf", body=b"GGUF" + b"\x00" * 64):
        path = tmp_path / name
        path.write_bytes(body)
        return str(path)

    def test_suffix_matches_what_verify_gguf_looks_for(self):
        from forgelm.verify._gguf import _SIDECAR_SUFFIX

        assert GGUF_SIDECAR_SUFFIX == _SIDECAR_SUFFIX

    def test_sidecar_is_in_sha256sum_binary_format(self, tmp_path):
        gguf = self._gguf(tmp_path)
        digest = _sha256_file(gguf)
        sidecar = _write_sha256_sidecar(gguf, digest)
        assert sidecar == gguf + ".sha256"
        assert open(sidecar, encoding="utf-8").read() == f"{digest} *model.gguf\n"

    # The fake file is not a parseable GGUF, so the metadata layer is switched off: these tests are about the sidecar,
    # and must give the same answer whether or not the optional `gguf` package is installed.
    _NO_METADATA = {"parsed": False, "error": None, "tensor_count": None}

    def test_verify_gguf_accepts_what_the_exporter_wrote(self, tmp_path):
        from forgelm.verify._gguf import verify_gguf

        gguf = self._gguf(tmp_path)
        _write_sha256_sidecar(gguf, _sha256_file(gguf))
        with patch("forgelm.verify._gguf._maybe_parse_metadata", return_value=self._NO_METADATA):
            result = verify_gguf(gguf)
        assert result.valid is True
        assert result.checks["sidecar_present"] is True and result.checks["sidecar_match"] is True

    def test_verify_gguf_catches_a_change_after_export(self, tmp_path):
        from forgelm.verify._gguf import verify_gguf

        gguf = self._gguf(tmp_path)
        _write_sha256_sidecar(gguf, _sha256_file(gguf))
        with open(gguf, "ab") as fh:
            fh.write(b"tampered")
        with patch("forgelm.verify._gguf._maybe_parse_metadata", return_value=self._NO_METADATA):
            result = verify_gguf(gguf)
        assert result.valid is False and result.checks["sidecar_match"] is False

    def test_a_failed_write_leaves_no_temporary_file(self, tmp_path):
        gguf = self._gguf(tmp_path)
        with patch("forgelm.export.os.replace", side_effect=OSError("disk full")):
            try:
                _write_sha256_sidecar(gguf, "0" * 64)
            except OSError:
                pass
            else:  # pragma: no cover - the patched replace must raise
                raise AssertionError("expected OSError")
        assert not os.path.exists(gguf + ".sha256") and not os.path.exists(gguf + ".sha256.tmp")


class TestExportWritesTheSidecar:
    def _run_export(self, tmp_path, quant, content=b"GGUF-mock-bytes"):
        output_path = str(tmp_path / "model.gguf")

        def fake_run(cmd, **kwargs):
            actual = cmd[cmd.index("--outfile") + 1] if "--outfile" in cmd else output_path
            with open(actual, "wb") as f:
                f.write(content)
            result = MagicMock()
            result.returncode, result.stderr, result.stdout = 0, "", ""
            return result

        stub = MagicMock()
        os.makedirs(str(tmp_path / "llama_cpp"), exist_ok=True)
        stub.__file__ = str(tmp_path / "llama_cpp" / "__init__.py")
        open(str(tmp_path / "llama_cpp" / "convert_hf_to_gguf.py"), "w").close()
        with patch.dict(sys.modules, {"llama_cpp": stub}), patch("subprocess.run", side_effect=fake_run):
            return output_path, export_model(str(tmp_path / "model"), output_path, quant=quant, update_integrity=False)

    def test_sidecar_sits_next_to_the_file_with_the_reported_digest(self, tmp_path):
        output_path, result = self._run_export(tmp_path, "q8_0")
        assert result.success is True and result.output_path == output_path
        text = open(output_path + ".sha256", encoding="utf-8").read()
        assert text == f"{result.sha256} *model.gguf\n"

    def test_k_quant_sidecar_belongs_to_the_intermediate_f16_file(self, tmp_path):
        output_path, result = self._run_export(tmp_path, "q4_k_m")
        assert result.success is True and result.output_path.endswith(".f16.gguf")
        assert os.path.isfile(result.output_path + ".sha256")
        assert not os.path.exists(output_path + ".sha256")  # the requested q4_k_m file does not exist yet

    def test_a_sidecar_that_cannot_be_written_fails_the_export_loudly(self, tmp_path):
        with patch("forgelm.export._write_sha256_sidecar", side_effect=OSError("read-only file system")):
            _, result = self._run_export(tmp_path, "q8_0")
        assert result.success is False and result.error_kind == "runtime"
        assert "SHA-256 sidecar could not be written" in result.error and "read-only" in result.error
        assert result.sha256 is not None  # the file exists and its digest is still reported

    def test_a_manifest_that_cannot_be_updated_is_logged_as_a_warning(self, tmp_path, caplog):
        (tmp_path / "model_integrity.json").write_text("{not json")
        result = ExportResult(success=True, output_path=str(tmp_path / "m.gguf"), sha256="abc")
        with caplog.at_level(logging.WARNING, logger="forgelm.export"):
            _update_integrity_manifest(str(tmp_path), result)
        assert any("Could not update model_integrity.json" in r.message for r in caplog.records)


class TestUpdateIntegrityManifest:
    def test_updates_existing_manifest(self, tmp_path):
        integrity_path = tmp_path / "model_integrity.json"
        integrity_path.write_text(json.dumps({"verified_at": "2026-01-01", "artifacts": []}))

        result = ExportResult(
            success=True,
            output_path=str(tmp_path / "model.gguf"),
            format="gguf",
            quant="q4_k_m",
            sha256="abc123",
            size_bytes=1024,
        )
        _update_integrity_manifest(str(tmp_path), result)

        with open(str(integrity_path)) as f:
            data = json.load(f)

        assert len(data["exported_artifacts"]) == 1
        artifact = data["exported_artifacts"][0]
        assert artifact["sha256"] == "abc123"
        assert artifact["quant"] == "q4_k_m"

    def test_no_error_when_manifest_missing(self, tmp_path):
        result = ExportResult(success=True, output_path=str(tmp_path / "model.gguf"), sha256="abc")
        # Should not raise even though model_integrity.json doesn't exist
        _update_integrity_manifest(str(tmp_path), result)

    def test_appends_multiple_artifacts(self, tmp_path):
        integrity_path = tmp_path / "model_integrity.json"
        integrity_path.write_text(json.dumps({"exported_artifacts": [{"sha256": "first"}]}))

        result = ExportResult(success=True, output_path="/m.gguf", sha256="second", quant="q8_0")
        _update_integrity_manifest(str(tmp_path), result)

        with open(str(integrity_path)) as f:
            data = json.load(f)
        assert len(data["exported_artifacts"]) == 2


# ---------------------------------------------------------------------------
# export_model — mocked converter
# ---------------------------------------------------------------------------


class TestExportModel:
    def _mock_successful_conversion(self, tmp_path, content=b"mock gguf data"):
        """Return a mock that simulates successful subprocess conversion."""
        output_path = str(tmp_path / "model.gguf")

        def fake_run(cmd, **kwargs):
            # Write to whatever path the converter was invoked with so K-quant
            # rerouting (output.gguf → output.f16.gguf) is handled transparently.
            actual = cmd[cmd.index("--outfile") + 1] if "--outfile" in cmd else output_path
            with open(actual, "wb") as f:
                f.write(content)
            result = MagicMock()
            result.returncode = 0
            result.stderr = ""
            result.stdout = "Conversion successful"
            return result

        return output_path, fake_run

    def test_unsupported_format_returns_failure(self, tmp_path):
        result = export_model(str(tmp_path / "model"), str(tmp_path / "out.xyz"), output_format="xyz")
        assert result.success is False
        assert "xyz" in result.error
        assert result.error_kind == "config"

    def test_unsupported_quant_returns_failure(self, tmp_path):
        result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"), quant="q99_k")
        assert result.success is False
        assert "q99_k" in result.error
        assert result.error_kind == "config"

    def test_missing_llama_cpp_returns_failure(self, tmp_path):
        with patch.dict(sys.modules, {"llama_cpp": None}):
            result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"))
        assert result.success is False
        assert "forgelm[export]" in result.error
        assert result.error_kind == "runtime"

    def test_successful_export_returns_sha256(self, tmp_path):
        output_path, fake_run = self._mock_successful_conversion(tmp_path)
        converter_path = str(tmp_path / "convert_hf_to_gguf.py")
        open(converter_path, "w").close()  # empty placeholder

        llama_cpp_stub = MagicMock()
        llama_cpp_stub.__file__ = str(tmp_path / "llama_cpp" / "__init__.py")
        # Put converter next to the package
        os.makedirs(str(tmp_path / "llama_cpp"), exist_ok=True)
        converter_in_pkg = str(tmp_path / "llama_cpp" / "convert_hf_to_gguf.py")
        open(converter_in_pkg, "w").close()

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(tmp_path / "model"),
                    output_path,
                    quant="q8_0",
                    update_integrity=False,
                )

        assert result.success is True
        assert result.sha256 is not None
        assert len(result.sha256) == 64  # SHA-256 hex digest
        assert result.size_bytes > 0
        assert result.quant == "q8_0"

    def test_kquant_produces_f16_intermediate(self, tmp_path):
        """K-quant requests must yield result.quant='f16' and a .f16.gguf path
        so the integrity manifest never claims a SHA-256 it can't back."""
        output_path, fake_run = self._mock_successful_conversion(tmp_path)
        llama_cpp_stub = MagicMock()
        os.makedirs(str(tmp_path / "llama_cpp"), exist_ok=True)
        llama_cpp_stub.__file__ = str(tmp_path / "llama_cpp" / "__init__.py")
        open(str(tmp_path / "llama_cpp" / "convert_hf_to_gguf.py"), "w").close()

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(tmp_path / "model"),
                    output_path,
                    quant="q4_k_m",
                    update_integrity=False,
                )

        assert result.success is True
        # Actual file written must reflect f16, not q4_k_m
        assert result.quant == "f16"
        assert result.output_path.endswith(".f16.gguf")
        assert os.path.isfile(result.output_path)

    def test_converter_exit_nonzero_returns_failure(self, tmp_path):
        llama_cpp_stub = MagicMock()
        os.makedirs(str(tmp_path / "llama_cpp"), exist_ok=True)
        llama_cpp_stub.__file__ = str(tmp_path / "llama_cpp" / "__init__.py")
        open(str(tmp_path / "llama_cpp" / "convert_hf_to_gguf.py"), "w").close()

        def failing_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 1
            m.stderr = "CUDA error"
            m.stdout = ""
            return m

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=failing_run):
                result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"))

        assert result.success is False
        assert "1" in result.error  # exit code in message

    def test_converter_not_found_in_package(self, tmp_path):
        llama_cpp_stub = MagicMock()
        os.makedirs(str(tmp_path / "llama_cpp"), exist_ok=True)
        llama_cpp_stub.__file__ = str(tmp_path / "llama_cpp" / "__init__.py")
        # Do NOT create convert_hf_to_gguf.py — simulate missing script

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"))

        assert result.success is False
        assert "not found" in result.error.lower() or "0.2.90" in result.error

    def test_integrity_manifest_updated_on_success(self, tmp_path):
        output_path = str(tmp_path / "model.gguf")
        model_dir = str(tmp_path / "model")
        os.makedirs(model_dir)

        # Create model_integrity.json
        integrity_path = os.path.join(model_dir, "model_integrity.json")
        with open(integrity_path, "w") as f:
            json.dump({"artifacts": []}, f)

        llama_cpp_stub = MagicMock()
        pkg_dir = str(tmp_path / "llama_cpp")
        os.makedirs(pkg_dir, exist_ok=True)
        llama_cpp_stub.__file__ = os.path.join(pkg_dir, "__init__.py")
        open(os.path.join(pkg_dir, "convert_hf_to_gguf.py"), "w").close()

        def fake_run(cmd, **kwargs):
            actual = cmd[cmd.index("--outfile") + 1] if "--outfile" in cmd else output_path
            with open(actual, "wb") as f:
                f.write(b"gguf data")
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            return m

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(model_dir, output_path, quant="q8_0", update_integrity=True)

        assert result.success is True
        with open(integrity_path) as f:
            data = json.load(f)
        assert len(data["exported_artifacts"]) == 1
        assert data["exported_artifacts"][0]["sha256"] == result.sha256

    def test_malformed_gguf_converter_env_var_is_config_error(self, tmp_path):
        """FORGELM_GGUF_CONVERTER pointing to a non-.py path must produce error_kind='config'."""
        env = {"FORGELM_GGUF_CONVERTER": "/tmp/convert.sh"}
        with patch.dict(os.environ, env, clear=False):
            result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"))
        assert result.success is False
        assert result.error_kind == "config"
        assert ".py" in result.error

    def test_missing_converter_script_in_package_is_runtime_error(self, tmp_path):
        """FileNotFoundError from _find_converter_script (missing .py) must produce error_kind='runtime'."""
        llama_cpp_stub = MagicMock()
        pkg_dir = str(tmp_path / "llama_cpp")
        os.makedirs(pkg_dir, exist_ok=True)
        llama_cpp_stub.__file__ = os.path.join(pkg_dir, "__init__.py")
        # Do NOT create convert_hf_to_gguf.py so _find_converter_script raises FileNotFoundError.

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            result = export_model(str(tmp_path / "model"), str(tmp_path / "out.gguf"))

        assert result.success is False
        assert result.error_kind == "runtime"
        # The hint must send the operator to the route that works (the script in a llama.cpp checkout), not to a
        # reinstall of llama-cpp-python, whose wheels do not carry the script.
        assert "FORGELM_GGUF_CONVERTER" in result.error and "llama.cpp checkout" in result.error
        assert "pip install" not in result.error

    def test_all_supported_quants_accepted(self, tmp_path):
        """Every quant in SUPPORTED_QUANTS must pass format/quant validation."""
        llama_cpp_stub = MagicMock()
        pkg_dir = str(tmp_path / "llama_cpp")
        os.makedirs(pkg_dir, exist_ok=True)
        llama_cpp_stub.__file__ = os.path.join(pkg_dir, "__init__.py")

        output_gguf = str(tmp_path / "model.gguf")

        def fake_run(cmd, **kwargs):
            actual = cmd[cmd.index("--outfile") + 1] if "--outfile" in cmd else output_gguf
            with open(actual, "wb") as f:
                f.write(b"data")
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            return m

        open(os.path.join(pkg_dir, "convert_hf_to_gguf.py"), "w").close()

        for quant in SUPPORTED_QUANTS:
            with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
                with patch("subprocess.run", side_effect=fake_run):
                    result = export_model(str(tmp_path), output_gguf, quant=quant, update_integrity=False)
            # Quant validation must not reject any SUPPORTED_QUANTS entry
            assert "Unsupported quantisation" not in (result.error or ""), (
                f"Export failed quant validation for {quant}: {result.error}"
            )

    def _stub_llama_cpp(self, tmp_path):
        """Place a converter script inside a stub llama_cpp package + return it."""
        llama_cpp_stub = MagicMock()
        pkg_dir = str(tmp_path / "llama_cpp")
        os.makedirs(pkg_dir, exist_ok=True)
        llama_cpp_stub.__file__ = os.path.join(pkg_dir, "__init__.py")
        open(os.path.join(pkg_dir, "convert_hf_to_gguf.py"), "w").close()
        return llama_cpp_stub

    def test_kquant_request_carries_structured_substitution_signal(self, tmp_path):
        """F2 (HIGH) regression: a K-quant request (incl. the CLI default
        q4_k_m) is silently produced as f16. ExportResult must carry a
        machine-readable substitution signal so a CI/CD JSON consumer can
        detect it did not get the artifact it asked for without scraping the
        warning out of the log stream."""
        output_path, fake_run = self._mock_successful_conversion(tmp_path)
        llama_cpp_stub = self._stub_llama_cpp(tmp_path)

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(tmp_path / "model"),
                    output_path,
                    quant="q4_k_m",
                    update_integrity=False,
                )

        assert result.success is True
        # The file actually written is f16 …
        assert result.quant == "f16"
        # … but the structured signal records the K-quant the operator asked for
        # plus the exact follow-up command to complete it.
        assert result.requested_quant == "q4_k_m"
        assert result.manual_step_required is True
        assert result.followup_command is not None
        assert "llama-quantize" in result.followup_command
        assert "Q4_K_M" in result.followup_command

    def test_direct_quant_has_no_substitution_signal(self, tmp_path):
        """A quant convert_hf_to_gguf.py emits directly (q8_0) must report no
        substitution: requested_quant == quant, no manual step, no follow-up."""
        output_path, fake_run = self._mock_successful_conversion(tmp_path)
        llama_cpp_stub = self._stub_llama_cpp(tmp_path)

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(tmp_path / "model"),
                    output_path,
                    quant="q8_0",
                    update_integrity=False,
                )

        assert result.success is True
        assert result.quant == "q8_0"
        assert result.requested_quant == "q8_0"
        assert result.manual_step_required is False
        assert result.followup_command is None

    def test_timeout_seconds_forwarded_to_converter_subprocess(self, tmp_path):
        """F6: the converter subprocess timeout is configurable via
        export_model(timeout_seconds=...) instead of a hardcoded 3600s."""
        output_path = str(tmp_path / "model.gguf")
        llama_cpp_stub = self._stub_llama_cpp(tmp_path)
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["timeout"] = kwargs.get("timeout")
            actual = cmd[cmd.index("--outfile") + 1]
            with open(actual, "wb") as f:
                f.write(b"gguf")
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = ""
            return m

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(tmp_path / "model"),
                    output_path,
                    quant="q8_0",
                    update_integrity=False,
                    timeout_seconds=123,
                )

        assert result.success is True
        assert captured["timeout"] == 123

    def test_creates_missing_output_parent_directory(self, tmp_path):
        """F7: export_model must create the output file's parent directory
        before invoking the converter (parity with _merge_adapter), so a
        not-yet-created ./exports/ dir does not surface as an opaque converter
        stderr failure."""
        nested_output = str(tmp_path / "exports" / "sub" / "model.gguf")
        assert not os.path.isdir(os.path.dirname(nested_output))
        llama_cpp_stub = self._stub_llama_cpp(tmp_path)

        def fake_run(cmd, **kwargs):
            actual = cmd[cmd.index("--outfile") + 1]
            # The parent must already exist by the time the converter runs.
            assert os.path.isdir(os.path.dirname(actual))
            with open(actual, "wb") as f:
                f.write(b"gguf")
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = ""
            return m

        with patch.dict(sys.modules, {"llama_cpp": llama_cpp_stub}):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(str(tmp_path / "model"), nested_output, quant="q8_0", update_integrity=False)

        assert result.success is True
        assert os.path.isfile(nested_output)


# ---------------------------------------------------------------------------
# export_model — adapter merge path (routed coverage: tests-standalone)
# ---------------------------------------------------------------------------


class TestExportModelAdapter:
    """The adapter-merge export path — ``_merge_adapter``, the ``merged_dir``
    construction/cleanup, and the merge-failure ``except`` branch — had zero
    test coverage. Mirrors the mocked-peft/transformers pattern used in
    tests/test_inference.py::TestLoadModel.test_adapter_is_merged."""

    def _stub_llama_cpp(self, tmp_path):
        llama_cpp_stub = MagicMock()
        pkg_dir = str(tmp_path / "llama_cpp")
        os.makedirs(pkg_dir, exist_ok=True)
        llama_cpp_stub.__file__ = os.path.join(pkg_dir, "__init__.py")
        open(os.path.join(pkg_dir, "convert_hf_to_gguf.py"), "w").close()
        return llama_cpp_stub

    def test_adapter_merged_then_converted_and_cleaned_up(self, tmp_path):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        output_path = str(tmp_path / "out.gguf")
        merged_dir = str(model_dir) + "_merged_for_export"

        llama_cpp_stub = self._stub_llama_cpp(tmp_path)
        torch_stub = MagicMock()
        transformers_stub = MagicMock()
        peft_stub = MagicMock()

        def fake_run(cmd, **kwargs):
            # The converter must be pointed at the merged dir (source_path),
            # proving the merge-then-convert wiring, and that dir must exist.
            assert cmd[2] == merged_dir
            assert os.path.isdir(merged_dir)
            actual = cmd[cmd.index("--outfile") + 1]
            with open(actual, "wb") as f:
                f.write(b"gguf")
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = ""
            return m

        mods = {
            "llama_cpp": llama_cpp_stub,
            "torch": torch_stub,
            "transformers": transformers_stub,
            "peft": peft_stub,
        }
        with patch.dict(sys.modules, mods):
            with patch("subprocess.run", side_effect=fake_run):
                result = export_model(
                    str(model_dir),
                    output_path,
                    quant="q8_0",
                    adapter=str(adapter_dir),
                    update_integrity=False,
                )

        assert result.success is True
        peft_stub.PeftModel.from_pretrained.assert_called_once()
        # Temporary merged dir cleaned up after a successful conversion.
        assert not os.path.isdir(merged_dir)

    def test_adapter_merged_dir_cleaned_up_on_converter_failure(self, tmp_path):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        output_path = str(tmp_path / "out.gguf")
        merged_dir = str(model_dir) + "_merged_for_export"

        llama_cpp_stub = self._stub_llama_cpp(tmp_path)
        mods = {
            "llama_cpp": llama_cpp_stub,
            "torch": MagicMock(),
            "transformers": MagicMock(),
            "peft": MagicMock(),
        }

        def failing_run(cmd, **kwargs):
            assert os.path.isdir(merged_dir)  # merge happened first
            m = MagicMock()
            m.returncode = 1
            m.stderr = "boom"
            m.stdout = ""
            return m

        with patch.dict(sys.modules, mods):
            with patch("subprocess.run", side_effect=failing_run):
                result = export_model(
                    str(model_dir),
                    output_path,
                    quant="q8_0",
                    adapter=str(adapter_dir),
                    update_integrity=False,
                )

        assert result.success is False
        # The finally-block cleanup must remove the merged dir even on failure.
        assert not os.path.isdir(merged_dir)

    @pytest.mark.parametrize("revision", [None, "release-tag"])
    def test_export_pins_both_base_loaders(self, tmp_path, monkeypatch, revision):
        sha = "a" * 40
        output = tmp_path / "out.gguf"
        adapter = tmp_path / "adapter"
        adapter.mkdir()
        query = MagicMock(return_value=sha)
        monkeypatch.setattr("forgelm.compliance._query_hub_model_revision", query)
        monkeypatch.setattr("forgelm.compliance._cached_snapshot_revision", query)

        staged = []

        def fake_run(cmd, **kwargs):
            assert os.path.isdir(cmd[2])
            assert os.path.dirname(os.path.dirname(cmd[2])) == str(tmp_path)
            staged.append(cmd[2])
            output.write_bytes(b"gguf")
            return MagicMock(returncode=0)

        transformers = MagicMock()
        peft = MagicMock()
        mods = {
            "llama_cpp": self._stub_llama_cpp(tmp_path),
            "torch": MagicMock(),
            "transformers": transformers,
            "peft": peft,
        }
        for name, module in mods.items():
            monkeypatch.setitem(sys.modules, name, module)
        with patch("subprocess.run", side_effect=fake_run):
            result = export_model("org/base", str(output), adapter=str(adapter), revision=revision, quant="q8_0")

        assert result.success is True
        assert len(staged) == 1
        assert not os.path.exists(staged[0])
        for loader in (transformers.AutoTokenizer, transformers.AutoModelForCausalLM):
            assert loader.from_pretrained.call_args.args == ("org/base",)
            assert loader.from_pretrained.call_args.kwargs["trust_remote_code"] is False
            if revision:
                assert loader.from_pretrained.call_args.kwargs["revision"] == sha
            else:
                assert "revision" not in loader.from_pretrained.call_args.kwargs
        if revision:
            query.assert_called_once_with("org/base", revision)
        else:
            query.assert_not_called()
        assert "revision" not in peft.PeftModel.from_pretrained.call_args.kwargs

    def test_hub_staging_keeps_name_and_digest_stable(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("forgelm.export._find_converter_script", lambda: "convert_hf_to_gguf.py")
        staged = []

        def stage(model_path, adapter_path, merged_dir, *, revision):
            assert not os.path.isdir(model_path)
            assert os.path.isdir(merged_dir)
            staged.append(merged_dir)

        def convert(cmd, *args):
            # The converter's metadata naming fallback depends on the source basename.
            metadata = json.dumps({"general.name": os.path.basename(cmd[2])})
            output = cmd[cmd.index("--outfile") + 1]
            with open(output, "wb") as handle:
                handle.write(b"GGUF" + metadata.encode("utf-8"))

        monkeypatch.setattr("forgelm.export._merge_adapter", stage)
        monkeypatch.setattr("forgelm.export._run_converter", convert)
        first = export_model("org/base", "first.gguf", adapter="adapter", quant="q8_0")
        # The output directory would shadow the Hub model if created before the merge.
        second = export_model("org/base", "org/base/out.gguf", adapter="adapter", quant="q8_0")

        assert first.success and second.success
        assert staged[0] != staged[1]
        assert not any(os.path.exists(os.path.dirname(path)) for path in staged)
        assert first.sha256 == second.sha256
        assert first.sha256 == hashlib.sha256((tmp_path / "first.gguf").read_bytes()).hexdigest()
        assert json.loads((tmp_path / "org/base/out.gguf").read_bytes()[4:]) == {"general.name": "model"}

    def test_hub_merge_interrupt_cleans_owned_scratch(self, tmp_path, monkeypatch):
        output = tmp_path / "out.gguf"
        converter = MagicMock()
        monkeypatch.setattr("forgelm.export._find_converter_script", lambda: "convert_hf_to_gguf.py")
        monkeypatch.setattr("forgelm.export._run_converter", converter)
        sentinel = tmp_path / "user-data"
        sentinel.write_bytes(b"keep")

        def interrupted_merge(model_path, adapter_path, merged_dir, *, revision=None):
            assert os.path.dirname(os.path.dirname(merged_dir)) == str(tmp_path)
            assert os.path.isdir(merged_dir)
            raise KeyboardInterrupt

        monkeypatch.setattr("forgelm.export._merge_adapter", interrupted_merge)

        with pytest.raises(KeyboardInterrupt):
            export_model("org/base", str(output), adapter="adapter", revision="a" * 40)

        converter.assert_not_called()
        assert list(tmp_path.iterdir()) == [sentinel]
        assert sentinel.read_bytes() == b"keep"

    def test_revision_without_adapter_is_a_config_error(self, tmp_path):
        result = export_model("org/base", str(tmp_path / "out.gguf"), revision="a" * 40)
        assert result.success is False
        assert result.error_kind == "config"
        assert "Provide --adapter" in result.error

    def test_adapter_merge_failure_returns_actionable_error(self, tmp_path):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        output_path = str(tmp_path / "out.gguf")

        llama_cpp_stub = self._stub_llama_cpp(tmp_path)
        transformers_stub = MagicMock()
        transformers_stub.AutoModelForCausalLM.from_pretrained.side_effect = RuntimeError("dtype mismatch")
        mods = {
            "llama_cpp": llama_cpp_stub,
            "torch": MagicMock(),
            "transformers": transformers_stub,
            "peft": MagicMock(),
        }

        with patch.dict(sys.modules, mods):
            with patch("subprocess.run") as run_mock:
                result = export_model(
                    str(model_dir),
                    output_path,
                    quant="q8_0",
                    adapter=str(adapter_dir),
                    update_integrity=False,
                )
                # Merge fails before the converter runs.
                run_mock.assert_not_called()

        assert result.success is False
        assert "Adapter merge failed" in result.error


# ---------------------------------------------------------------------------
# CLI dispatcher: text-mode manual_step_required follow-up line
# ---------------------------------------------------------------------------


class TestExportCmdTextModeFollowup:
    """Regression: the text-mode success branch previously printed only
    'Export complete: ...' even when result.manual_step_required is True,
    silently omitting the mandatory llama-quantize follow-up step that the
    JSON envelope already exposes via requested_quant/followup_command."""

    def _make_args(self):
        args = MagicMock()
        args.model_path = "/fake/model"
        args.output = "/fake/out.gguf"
        args.format = "gguf"
        args.quant = "q4_k_m"
        args.adapter = None
        args.no_integrity_update = False
        return args

    def test_manual_step_required_prints_followup_command_in_text_mode(self, caplog):
        from forgelm.cli.subcommands._export import _run_export_cmd

        fake_result = ExportResult(
            success=True,
            output_path="/fake/out.f16.gguf",
            format="gguf",
            quant="f16",
            requested_quant="q4_k_m",
            manual_step_required=True,
            followup_command="llama-quantize /fake/out.f16.gguf /fake/out.gguf Q4_K_M",
            sha256="a" * 64,
            size_bytes=123,
        )

        with patch("forgelm.export.export_model", return_value=fake_result):
            with caplog.at_level(logging.INFO, logger="forgelm.cli"):
                _run_export_cmd(self._make_args(), output_format="text")

        assert "Manual quantization step required" in caplog.text
        assert fake_result.followup_command in caplog.text

    def test_no_manual_step_omits_followup_line_in_text_mode(self, caplog):
        from forgelm.cli.subcommands._export import _run_export_cmd

        fake_result = ExportResult(
            success=True,
            output_path="/fake/out.gguf",
            format="gguf",
            quant="q8_0",
            requested_quant="q8_0",
            manual_step_required=False,
            followup_command=None,
            sha256="b" * 64,
            size_bytes=456,
        )

        with patch("forgelm.export.export_model", return_value=fake_result):
            with caplog.at_level(logging.INFO, logger="forgelm.cli"):
                _run_export_cmd(self._make_args(), output_format="text")

        assert "Manual quantization step required" not in caplog.text
