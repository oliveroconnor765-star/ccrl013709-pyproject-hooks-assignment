"""Tests for wheel/editable-wheel metadata fallback boundaries.

Covers:
- Fallback-built wheel reuse by the matching later build call
- Stale/ambiguous marker handling (no wheel, multiple wheels, unrelated dir)
- Metadata extraction: single dist-info accepted, zero or multiple rejected
- Isolation between neighboring temporary directories
- Compatibility with HookMissing, editable fallback, and direct builds
"""

import io
import os
import zipfile
from os.path import abspath, dirname
from os.path import join as pjoin

import pytest
from testpath import assert_isfile, modified_env
from testpath.tempdir import TemporaryDirectory

from pyproject_hooks import BuildBackendHookCaller, HookMissing
from pyproject_hooks._in_process._in_process import (
    WHEEL_BUILT_MARKER,
    _dist_info_files,
    _find_already_built_wheel,
    _get_wheel_metadata_from_wheel,
)
from tests.compat import tomllib

SAMPLES_DIR = pjoin(dirname(abspath(__file__)), "samples")
BUILDSYS_PKGS = pjoin(SAMPLES_DIR, "buildsys_pkgs")


def get_hooks(pkg):
    source_dir = pjoin(SAMPLES_DIR, pkg)
    with open(pjoin(source_dir, "pyproject.toml"), "rb") as f:
        data = tomllib.load(f)
    return BuildBackendHookCaller(source_dir, data["build-system"]["build-backend"])


def _make_wheel_bytes(entries):
    """Build an in-memory wheel zip from a dict of {arcname: content}."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for arcname, content in entries.items():
            zf.writestr(arcname, content)
    return buf.getvalue()


def _write_wheel(directory, name, entries):
    """Write a wheel file into *directory* and return the basename."""
    data = _make_wheel_bytes(entries)
    path = pjoin(directory, name)
    with open(path, "wb") as f:
        f.write(data)
    return name


# ---------------------------------------------------------------------------
# _dist_info_files -- metadata subtree identification
# ---------------------------------------------------------------------------


class TestDistInfoFiles:
    """Extraction accepts one unambiguous .dist-info directory."""

    def test_single_dist_info(self):
        """One .dist-info directory with several files is accepted."""
        data = _make_wheel_bytes(
            {
                "pkg-1.0.dist-info/METADATA": "Name: pkg",
                "pkg-1.0.dist-info/WHEEL": "Wheel-Version: 1.0",
                "pkg-1.0.dist-info/RECORD": "",
                "pkg/__init__.py": "",
            }
        )
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            result = _dist_info_files(zf)
        # All three dist-info members returned, non-dist-info file excluded
        assert sorted(result) == [
            "pkg-1.0.dist-info/METADATA",
            "pkg-1.0.dist-info/RECORD",
            "pkg-1.0.dist-info/WHEEL",
        ]

    def test_no_dist_info_raises(self):
        """A wheel with no .dist-info directory fails deterministically."""
        data = _make_wheel_bytes({"pkg/__init__.py": ""})
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(Exception, match="No .dist-info"):
                _dist_info_files(zf)

    def test_multiple_distinct_dist_info_raises(self):
        """Multiple distinct .dist-info roots are rejected, not silently merged."""
        data = _make_wheel_bytes(
            {
                "a-1.0.dist-info/METADATA": "Name: a",
                "b-2.0.dist-info/METADATA": "Name: b",
            }
        )
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(Exception, match="Multiple .dist-info"):
                _dist_info_files(zf)

    def test_dist_info_without_hyphen_ignored(self):
        """Directories not matching NAME-VERSION.dist-info/ are ignored."""
        data = _make_wheel_bytes(
            {
                "bad.dist-info/METADATA": "Name: bad",
                "pkg-1.0.dist-info/METADATA": "Name: pkg",
            }
        )
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            result = _dist_info_files(zf)
        assert result == ["pkg-1.0.dist-info/METADATA"]


# ---------------------------------------------------------------------------
# _get_wheel_metadata_from_wheel -- metadata extraction from a wheel
# ---------------------------------------------------------------------------


class TestGetWheelMetadataFromWheel:
    """Metadata extraction creates a marker and extracts only the dist-info subtree."""

    def test_extracts_metadata_and_creates_marker(self):
        with TemporaryDirectory() as td:
            whl_name = _write_wheel(
                td,
                "pkg-1.0.whl",
                {
                    "pkg-1.0.dist-info/METADATA": "Name: pkg",
                    "pkg-1.0.dist-info/WHEEL": "Wheel-Version: 1.0",
                    "pkg/__init__.py": "# code",
                },
            )
            result = _get_wheel_metadata_from_wheel(whl_name, td, {})

            assert result == "pkg-1.0.dist-info"
            # Marker file must exist
            assert_isfile(pjoin(td, WHEEL_BUILT_MARKER))
            # Metadata files extracted
            assert_isfile(pjoin(td, "pkg-1.0.dist-info", "METADATA"))
            assert_isfile(pjoin(td, "pkg-1.0.dist-info", "WHEEL"))
            # Non-dist-info content is NOT extracted
            assert not os.path.exists(pjoin(td, "pkg", "__init__.py"))

    def test_no_dist_info_in_wheel_raises(self):
        with TemporaryDirectory() as td:
            _write_wheel(td, "bad-1.0.whl", {"pkg/__init__.py": ""})
            with pytest.raises(Exception, match="No .dist-info"):
                _get_wheel_metadata_from_wheel("bad-1.0.whl", td, {})

    def test_multiple_dist_info_in_wheel_raises(self):
        with TemporaryDirectory() as td:
            _write_wheel(
                td,
                "multi-1.0.whl",
                {
                    "a-1.0.dist-info/METADATA": "Name: a",
                    "b-2.0.dist-info/METADATA": "Name: b",
                },
            )
            with pytest.raises(Exception, match="Multiple .dist-info"):
                _get_wheel_metadata_from_wheel("multi-1.0.whl", td, {})


# ---------------------------------------------------------------------------
# _find_already_built_wheel -- marker and wheel discovery
# ---------------------------------------------------------------------------


class TestFindAlreadyBuiltWheel:
    """Stale or ambiguous build artifacts do not cause reuse."""

    def test_none_metadata_directory(self):
        assert _find_already_built_wheel(None) is None

    def test_empty_string_metadata_directory(self):
        assert _find_already_built_wheel("") is None

    def test_no_marker_file(self):
        """Without the marker the previously-built wheel is not reused."""
        with TemporaryDirectory() as parent:
            distinfo = pjoin(parent, "pkg-1.0.dist-info")
            os.makedirs(distinfo)
            _write_wheel(
                parent,
                "pkg-1.0.whl",
                {"pkg-1.0.dist-info/METADATA": "Name: pkg"},
            )
            assert _find_already_built_wheel(distinfo) is None

    def test_marker_and_one_wheel(self):
        """Marker + exactly one .whl yields the wheel for reuse."""
        with TemporaryDirectory() as parent:
            distinfo = pjoin(parent, "pkg-1.0.dist-info")
            os.makedirs(distinfo)
            _write_wheel(
                parent,
                "pkg-1.0.whl",
                {"pkg-1.0.dist-info/METADATA": "Name: pkg"},
            )
            open(pjoin(parent, WHEEL_BUILT_MARKER), "wb").close()

            result = _find_already_built_wheel(distinfo)
            assert result is not None
            assert os.path.basename(result) == "pkg-1.0.whl"

    def test_marker_but_no_wheel(self, capsys):
        """Marker exists but the wheel was removed -- no reuse."""
        with TemporaryDirectory() as parent:
            distinfo = pjoin(parent, "pkg-1.0.dist-info")
            os.makedirs(distinfo)
            open(pjoin(parent, WHEEL_BUILT_MARKER), "wb").close()

            result = _find_already_built_wheel(distinfo)
            assert result is None
            captured = capsys.readouterr()
            assert "no .whl files" in captured.out

    def test_marker_and_multiple_wheels(self, capsys):
        """More than one candidate wheel -- no reuse, backend called normally."""
        with TemporaryDirectory() as parent:
            distinfo = pjoin(parent, "pkg-1.0.dist-info")
            os.makedirs(distinfo)
            _write_wheel(
                parent,
                "pkg-1.0.whl",
                {"pkg-1.0.dist-info/METADATA": "Name: pkg"},
            )
            _write_wheel(
                parent,
                "other-2.0.whl",
                {"other-2.0.dist-info/METADATA": "Name: other"},
            )
            open(pjoin(parent, WHEEL_BUILT_MARKER), "wb").close()

            result = _find_already_built_wheel(distinfo)
            assert result is None
            captured = capsys.readouterr()
            assert "multiple" in captured.out.lower()

    def test_unrelated_metadata_directory(self):
        """A metadata dir unrelated to the fallback does not trigger reuse."""
        with TemporaryDirectory() as parent:
            unrelated = pjoin(parent, "unrelated", "fake-1.0.dist-info")
            os.makedirs(unrelated)
            assert _find_already_built_wheel(unrelated) is None


# ---------------------------------------------------------------------------
# Fallback wheel reuse -- integration through the hook caller
# ---------------------------------------------------------------------------


class TestFallbackWheelReuse:
    """A wheel built during the metadata fallback is reused by the matching
    later build call, without invoking the backend build hook a second time."""

    def test_wheel_reuse_for_build_wheel(self):
        """prepare_metadata fallback then build_wheel reuses the cached wheel."""
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as metadatadir:
            with TemporaryDirectory() as wheeldir:
                with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                    distinfo = hooks.prepare_metadata_for_build_wheel(
                        metadatadir, {}
                    )
                    assert_isfile(pjoin(metadatadir, distinfo, "METADATA"))

                    # The fallback should have left a wheel and marker
                    assert os.path.isfile(
                        pjoin(metadatadir, WHEEL_BUILT_MARKER)
                    )
                    wheels = [
                        f
                        for f in os.listdir(metadatadir)
                        if f.endswith(".whl")
                    ]
                    assert len(wheels) == 1

                    # build_wheel with the dist-info metadata_directory
                    # reuses the pre-built wheel (copy, no second build)
                    whl_name = hooks.build_wheel(
                        wheeldir,
                        {},
                        metadata_directory=pjoin(metadatadir, distinfo),
                    )

                assert whl_name.endswith(".whl")
                assert_isfile(pjoin(wheeldir, whl_name))
                assert zipfile.is_zipfile(pjoin(wheeldir, whl_name))

    def test_wheel_reuse_for_build_editable(self):
        """prepare_metadata_for_build_editable fallback then build_editable
        reuses the cached wheel."""
        hooks = get_hooks("pkg3")
        with TemporaryDirectory() as metadatadir:
            with TemporaryDirectory() as wheeldir:
                with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                    distinfo = hooks.prepare_metadata_for_build_editable(
                        metadatadir, {}
                    )
                    assert_isfile(pjoin(metadatadir, distinfo, "METADATA"))

                    assert os.path.isfile(
                        pjoin(metadatadir, WHEEL_BUILT_MARKER)
                    )

                    whl_name = hooks.build_editable(
                        wheeldir,
                        {},
                        metadata_directory=pjoin(metadatadir, distinfo),
                    )

                assert whl_name.endswith(".whl")
                assert_isfile(pjoin(wheeldir, whl_name))

    def test_build_wheel_without_metadata_dir_calls_backend(self):
        """build_wheel with no metadata_directory always calls the backend."""
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as wheeldir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                whl_name = hooks.build_wheel(wheeldir, {})
            assert whl_name.endswith(".whl")
            assert_isfile(pjoin(wheeldir, whl_name))


# ---------------------------------------------------------------------------
# Isolation -- neighboring temp directories must not leak artifacts
# ---------------------------------------------------------------------------


class TestFallbackIsolation:
    """Repeated fallback/build cycles in neighboring temporary directories
    do not leak markers, wheels, or extracted metadata into each other."""

    def test_neighboring_fallback_dirs_are_isolated(self):
        hooks = get_hooks("pkg2")
        with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
            with TemporaryDirectory() as meta1:
                with TemporaryDirectory() as meta2:
                    di1 = hooks.prepare_metadata_for_build_wheel(meta1, {})
                    di2 = hooks.prepare_metadata_for_build_wheel(meta2, {})

                    # Each has its own marker and wheel
                    assert os.path.isfile(pjoin(meta1, WHEEL_BUILT_MARKER))
                    assert os.path.isfile(pjoin(meta2, WHEEL_BUILT_MARKER))

                    wheels1 = [
                        f for f in os.listdir(meta1) if f.endswith(".whl")
                    ]
                    wheels2 = [
                        f for f in os.listdir(meta2) if f.endswith(".whl")
                    ]
                    assert len(wheels1) == 1
                    assert len(wheels2) == 1

                    with TemporaryDirectory() as wd1:
                        with TemporaryDirectory() as wd2:
                            w1 = hooks.build_wheel(
                                wd1,
                                {},
                                metadata_directory=pjoin(meta1, di1),
                            )
                            w2 = hooks.build_wheel(
                                wd2,
                                {},
                                metadata_directory=pjoin(meta2, di2),
                            )

                            assert_isfile(pjoin(wd1, w1))
                            assert_isfile(pjoin(wd2, w2))

                            # Each output directory has only its own wheel
                            assert os.listdir(wd1) == [w1]
                            assert os.listdir(wd2) == [w2]

    def test_stale_marker_in_old_dir_does_not_affect_new_dir(self):
        hooks = get_hooks("pkg2")
        with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
            with TemporaryDirectory() as stale_dir:
                # Simulate a stale marker with no wheel
                open(pjoin(stale_dir, WHEEL_BUILT_MARKER), "wb").close()
                os.makedirs(pjoin(stale_dir, "pkg2-0.5.dist-info"))

                with TemporaryDirectory() as fresh_dir:
                    whl = hooks.build_wheel(fresh_dir, {})
                    assert_isfile(pjoin(fresh_dir, whl))


# ---------------------------------------------------------------------------
# Compatibility -- existing HookMissing and direct-build behavior
# ---------------------------------------------------------------------------


class TestFallbackCompatibility:
    """Existing HookMissing, editable fallback, and direct backend build
    behavior remain compatible."""

    def test_hook_missing_when_fallback_disabled_wheel(self):
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as metadatadir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                with pytest.raises(HookMissing) as exc_info:
                    hooks.prepare_metadata_for_build_wheel(
                        metadatadir, {}, _allow_fallback=False
                    )
                assert exc_info.value.hook_name == "prepare_metadata_for_build_wheel"

    def test_hook_missing_when_fallback_disabled_editable(self):
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as metadatadir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                with pytest.raises(HookMissing) as exc_info:
                    hooks.prepare_metadata_for_build_editable(
                        metadatadir, {}, _allow_fallback=False
                    )
                assert exc_info.value.hook_name == "prepare_metadata_for_build_editable"

    def test_hook_missing_when_build_editable_absent(self):
        """pkg2 has no build_editable -- editable metadata fallback raises."""
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as metadatadir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                with pytest.raises(HookMissing) as exc_info:
                    hooks.prepare_metadata_for_build_editable(metadatadir, {})
                assert exc_info.value.hook_name == "build_editable"

    def test_direct_prepare_metadata_no_fallback_needed(self):
        """pkg1 has prepare_metadata_for_build_wheel -- no fallback invoked."""
        hooks = get_hooks("pkg1")
        with TemporaryDirectory() as metadatadir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                hooks.prepare_metadata_for_build_wheel(metadatadir, {})
            assert_isfile(pjoin(metadatadir, "pkg1-0.5.dist-info", "METADATA"))
            # No marker because the direct hook was used, not the fallback
            assert not os.path.exists(pjoin(metadatadir, WHEEL_BUILT_MARKER))

    def test_direct_build_editable(self):
        """pkg1 has build_editable -- direct build works."""
        hooks = get_hooks("pkg1")
        with TemporaryDirectory() as builddir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                whl_file = hooks.build_editable(builddir, {})
            assert whl_file.endswith(".whl")
            assert_isfile(pjoin(builddir, whl_file))

    def test_fallback_metadata_matches_wheel_content(self):
        """Metadata obtained via fallback matches what is inside the wheel."""
        hooks = get_hooks("pkg2")
        with TemporaryDirectory() as metadatadir:
            with modified_env({"PYTHONPATH": BUILDSYS_PKGS}):
                distinfo = hooks.prepare_metadata_for_build_wheel(
                    metadatadir, {}
                )
            meta_path = pjoin(metadatadir, distinfo, "METADATA")
            assert_isfile(meta_path)
            with open(meta_path) as f:
                content = f.read()
            assert "Name: pkg2" in content
