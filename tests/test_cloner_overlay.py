# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Test virt-clone --keep-backingstore on real files
"""

import errno
import os
import struct
import unittest.mock

import pytest

from tests import utils
from tests import virtclone

BASE_DATA = b"base image" * 1000


def _build_qcow2(path, backing, version=3, features=0, size=None):
    """
    Write a file with a valid qcow2 header, followed by some data. We don't
    need qemu-img, because nothing in virt-clone interprets the contents
    """
    backing = os.fsencode(backing or "")
    size = len(backing) if size is None else size
    header = struct.pack(">4sIQI", b"QFI\xfb", version, 512 if backing else 0, size)
    header = header.ljust(72, b"\0") + struct.pack(">Q", features)
    header = header.ljust(100, b"\0") + struct.pack(">I", 104)
    data = header.ljust(512, b"\0") + backing
    # Data, a hole, data that isn't block aligned, and a hole at the end
    data = data.ljust(128 * 1024, b"\x22") + b"\0" * 256 * 1024
    data += b"\x33" * 100001 + b"\0" * 256 * 1024
    path.write_bytes(data)
    return data


def _build_xml(disks):
    xml = """<domain type='test'>
  <name>overlay-orig</name>
  <memory>65536</memory>
  <os>
    <type arch='i686'>hvm</type>
  </os>
  <devices>
"""
    for idx, (path, fmt) in enumerate(disks):
        xml += f"""    <disk type='file' device='disk'>
      <driver name='qemu' type='{fmt}'/>
      <source file='{path}'/>
      <target dev='vd{"abc"[idx]}' bus='virtio'/>
    </disk>
"""
    return xml + "  </devices>\n</domain>\n"


class _Env:
    def __init__(self, tmp_path, capsys):
        self.dir = tmp_path
        self.capsys = capsys
        # Don't use the cached connection, we define VMs with fixed UUIDs
        self.conn = utils.URIs.openconn(utils.URIs.test_default)
        self.base = tmp_path / "base.qcow2"
        self.base.write_bytes(BASE_DATA)
        self.top = tmp_path / "top.qcow2"
        self.top_data = _build_qcow2(self.top, str(self.base))
        self.new = tmp_path / "new.qcow2"

    def run_clone(self, args, disks):
        xmlpath = self.dir / "orig.xml"
        xmlpath.write_text(_build_xml(disks or [(self.top, "qcow2")]))
        argv = ["virt-clone", "--original-xml", str(xmlpath), "--name", "overlay-new"]
        with unittest.mock.patch("sys.argv", argv + ["--keep-backingstore"] + args):
            virtclone.main(conn=self.conn)

    def _get_names(self):
        return [dom.name() for dom in self.conn.listAllDomains()]

    def clone(self, *args, disks=None):
        self.run_clone(list(args), disks)
        assert "overlay-new" in self._get_names()
        self.check_originals()
        return self.conn.lookupByName("overlay-new").XMLDesc(0)

    def clone_fails(self, match, *args, disks=None):
        before = sorted(self.dir.rglob("*"))
        with pytest.raises((SystemExit, RuntimeError, ValueError)) as excinfo:
            self.run_clone(list(args), disks)
        out, err = self.capsys.readouterr()
        assert match in str(excinfo.value) + out + err
        assert "created successfully" not in out
        assert "overlay-new" not in self._get_names()
        assert set(self.dir.rglob("*")) - set(before) <= {self.dir / "orig.xml"}
        self.check_originals()

    def check_originals(self):
        assert self.base.read_bytes() == BASE_DATA
        assert self.top.read_bytes() == self.top_data


@pytest.fixture(name="env")
def _env(tmp_path, capsys):
    return _Env(tmp_path, capsys)


def test_overlay_copy(env):
    xml = env.clone("--file", str(env.new))
    assert env.new.read_bytes() == env.top_data
    assert f"<source file='{env.new}'/>" in xml
    assert "type='qcow2'" in xml


def test_overlay_auto_clone(env):
    env.clone("--auto-clone")
    assert (env.dir / "top-clone.qcow2").read_bytes() == env.top_data


def test_overlay_skip_copy(env):
    # Disks that aren't cloned don't need a backing file
    raw = env.dir / "data.img"
    raw.write_bytes(b"raw")
    disks = [(raw, "raw"), (env.top, "qcow2")]
    xml = env.clone("--skip-copy", "vda", "--file", str(env.new), disks=disks)
    assert env.new.read_bytes() == env.top_data
    assert f"<source file='{raw}'/>" in xml


@pytest.mark.parametrize("backing", ["nbd://example.com/disk", "json:{}", "../base.qcow2"])
def test_overlay_backing_names(env, backing):
    # Relative names are fine if they resolve to the same file
    for name in ["src", "dst"]:
        (env.dir / name).mkdir()
    src = env.dir / "src" / "a.qcow2"
    dst = env.dir / "dst" / "a.qcow2"
    data = _build_qcow2(src, backing)
    env.clone("--file", str(dst), disks=[(src, "qcow2")])
    assert dst.read_bytes() == data


def test_overlay_relative_moved(env):
    src = env.dir / "relative.qcow2"
    _build_qcow2(src, "base.qcow2")
    (env.dir / "sub").mkdir()
    dst = env.dir / "sub" / "new.qcow2"
    disks = [(src, "qcow2")]
    env.clone_fails("uses relative backing file", "--file", str(dst), disks=disks)
    # A different file with the same name isn't good enough
    (env.dir / "sub" / "base.qcow2").write_bytes(b"other")
    env.clone_fails("uses relative backing file", "--file", str(dst), disks=disks)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"backing": None}, "does not have a backing file"),
        ({"backing": "/missing/base"}, "does not exist or is not accessible"),
        ({"backing": "missing"}, "does not exist or is not accessible"),
        ({"backing": "base.qcow2", "features": 4}, "uses an external data file"),
        ({"backing": "base.qcow2", "version": 1}, "unsupported qcow2 version 1"),
        ({"backing": "base.qcow2", "version": 4}, "unsupported qcow2 version 4"),
        ({"backing": "base.qcow2", "size": 0}, "invalid backing file name"),
        ({"backing": "base.qcow2", "size": 1024}, "invalid backing file name"),
        ({"backing": "base\0qcow2"}, "invalid backing file name"),
    ],
)
def test_overlay_bad_source(env, kwargs, match):
    # The bad disk is last, to check that nothing is copied before that
    bad = env.dir / "bad.qcow2"
    _build_qcow2(bad, **kwargs)
    disks = [(env.top, "qcow2"), (bad, "qcow2")]
    env.clone_fails(
        match, "--file", str(env.new), "--file", str(env.dir / "new2.qcow2"), disks=disks
    )
    env.clone_fails(match, "--auto-clone", disks=disks)


@pytest.mark.parametrize(
    ("version", "length", "header_length"),
    [(2, 4, 0), (2, 71, 0), (3, 72, 0), (3, 103, 0), (3, 512, 103)],
)
def test_overlay_truncated_header(env, version, length, header_length):
    # The backing file name is valid and within the remaining part of the file
    header = struct.pack(">4sIQI", b"QFI\xfb", version, 24, len("base.qcow2")).ljust(24, b"\0")
    header = (header + b"base.qcow2").ljust(100, b"\0") + struct.pack(">I", header_length)
    bad = env.dir / "bad.qcow2"
    bad.write_bytes(header.ljust(512, b"\0")[:length])
    disks = [(env.top, "qcow2"), (bad, "qcow2")]
    env.clone_fails("truncated qcow2 header", "--auto-clone", disks=disks)


def test_overlay_version2(env):
    src = env.dir / "v2.qcow2"
    data = _build_qcow2(src, "base.qcow2", version=2)
    env.clone("--file", str(env.new), disks=[(src, "qcow2")])
    assert env.new.read_bytes() == data


def test_overlay_not_qcow2(env):
    bad = env.dir / "short.img"
    bad.write_bytes(b"raw")
    env.clone_fails("is not a qcow2 image", "--auto-clone", disks=[(bad, "qcow2")])
    # The VM config decides the format, not the disk contents
    env.clone_fails("requires a qcow2 file", "--auto-clone", disks=[(env.top, "raw")])


def test_overlay_bad_destination(env):
    checks = ["--check", "all=off"]
    env.new.write_bytes(b"existing")
    env.clone_fails("already exists", "--file", str(env.new), *checks)
    assert env.new.read_bytes() == b"existing"

    link = env.dir / "link"
    link.symlink_to(env.dir / "nowhere")
    env.clone_fails("already exists", "--file", str(link), *checks)
    env.clone_fails("already exists", "--file", str(env.top), *checks)

    path = str(env.dir / "same.qcow2")
    disks = [(env.top, "qcow2")] * 2
    env.clone_fails("more than one new disk", "--file", path, "--file", path, disks=disks)


def test_overlay_block_destination(env):
    conn = utils.URIs.open_testdriver_cached()
    with unittest.mock.patch.object(env, "conn", conn):
        env.clone_fails("new disk to be a file", "--file", "/dev/pool-logical/overlay")


def test_overlay_destination_race(env):
    # File shows up after validation, and must not be touched
    def _define(_xml):
        env.new.write_bytes(b"existing")
        return unittest.mock.Mock()

    with unittest.mock.patch.object(env.conn, "defineXML", _define, create=True):
        with pytest.raises(RuntimeError, match=os.strerror(errno.EEXIST)):
            env.run_clone(["--file", str(env.new)], None)
    assert env.new.read_bytes() == b"existing"


class _FailingFile:
    """
    Wrap the destination file and fail the requested operation
    """

    def __init__(self, fobj, failop, error):
        self._fobj = fobj
        self._failop = failop
        self._error = error

    def _call(self, name, *args):
        if name == self._failop:
            raise self._error
        return getattr(self._fobj, name)(*args)

    def write(self, data):
        # Fail after some data was already written
        if self._fobj.tell():
            return self._call("write", data)
        return self._fobj.write(data)

    def seek(self, *args):
        return self._fobj.seek(*args)

    def truncate(self):
        return self._call("truncate")

    def fileno(self):
        return self._fobj.fileno()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._fobj.close()
        self._call("close")


@pytest.mark.parametrize("failop", ["write", "truncate", "fsync", "close"])
def test_overlay_copy_errors(env, failop):
    error = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def _open(path, mode="r", **kwargs):
        fobj = open(path, mode, **kwargs)
        return _FailingFile(fobj, failop, error) if mode == "xb" else fobj

    fsync = unittest.mock.Mock(side_effect=error if failop == "fsync" else None)
    with unittest.mock.patch("virtinst.diskbackend.open", _open, create=True):
        with unittest.mock.patch("os.fsync", fsync):
            env.clone_fails(os.strerror(errno.ENOSPC), "--file", str(env.new))


def test_overlay_interrupted(env):
    with unittest.mock.patch("os.fsync", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            env.run_clone(["--file", str(env.new)], None)
    assert not env.new.exists()
    env.check_originals()
