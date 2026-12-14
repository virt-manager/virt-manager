# Copyright (C) 2013, 2015 Red Hat, Inc.
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import os
import tempfile
import uuid

import libvirt
import pytest

from tests import utils

from virtinst import CloneCancelled
from virtinst import Cloner


CLI_XMLDIR = utils.DATADIR + "/cli/virtclone/"


def test_clone_unmanaged():
    """
    Test that unmanaged storage duplication via the clone wizard
    actually copies data
    """
    xmlpath = CLI_XMLDIR + "clone-disk.xml"
    conn = utils.URIs.open_testdefault_cached()
    xml = open(xmlpath).read()

    tmp1 = tempfile.NamedTemporaryFile()
    tmp2 = tempfile.NamedTemporaryFile()
    inp1 = os.path.abspath(__file__)
    inp2 = xmlpath

    xml = xml.replace("/tmp/__virtinst_cli_exist1.img", inp1)
    xml = xml.replace("/tmp/__virtinst_cli_exist2.img", inp2)
    cloner = Cloner(conn, src_xml=xml)

    diskinfos = cloner.get_nonshare_diskinfos()
    assert len(diskinfos) == 2
    diskinfos[0].set_new_path(tmp1.name, False)
    diskinfos[1].set_new_path(tmp2.name, False)

    cloner.prepare()
    cloner.start_duplicate(None)

    assert open(tmp1.name).read() == open(inp1).read()
    assert open(tmp2.name).read() == open(inp2).read()


def test_generate_name():
    conn = utils.URIs.open_testdriver_cached()

    def _g(n):
        return Cloner.generate_clone_name(conn, n)

    assert _g("test") == "test-clone1"
    assert _g("test-clone-simple") == "test-clone-simple-clone"
    assert _g("test-clone-simple-clone") == "test-clone-simple-clone1"
    assert _g("test-clone-simple-clone5") == "test-clone-simple-clone6"


class _CancelMeter:
    """
    Progress meter that cancels the clone when the given call
    ("start", "update" or "end") is first made, and counts calls
    """

    def __init__(self, cloner, cancel_on):
        self.cloner = cloner
        self.cancel_on = cancel_on
        self.counts = {"start": 0, "update": 0, "end": 0}

    def _call(self, name):
        self.counts[name] += 1
        if name == self.cancel_on:
            self.cloner.cancel()

    def start(self, *_args, **_kwargs):
        self._call("start")

    def update(self, *_args, **_kwargs):
        self._call("update")

    def end(self, *_args, **_kwargs):
        self._call("end")


def _assert_guest_gone(conn, name):
    with pytest.raises(libvirt.libvirtError):
        conn.lookupByName(name)


def _build_local_cloner(tmpdir, existing_dest=False):
    """
    Clone of a VM with two local disks. The first is 25MB, so copying
    it takes 3 chunks.
    """
    conn = utils.URIs.open_testdefault_cached()
    xml = open(CLI_XMLDIR + "clone-disk.xml").read()
    paths = {n: os.path.join(tmpdir, n) for n in ["src1", "src2", "new1", "new2"]}
    for name, size in [("src1", 25 * 1024 * 1024), ("src2", 1024)]:
        with open(paths[name], "wb") as fobj:
            fobj.write(b"x" * size)
    if existing_dest:
        with open(paths["new1"], "w") as fobj:
            fobj.write("precious data")

    xml = xml.replace("/tmp/__virtinst_cli_exist1.img", paths["src1"])
    xml = xml.replace("/tmp/__virtinst_cli_exist2.img", paths["src2"])
    cloner = Cloner(conn, src_xml=xml)
    cloner.set_clone_name("cancel-local-clone")
    # The test connection is shared and uses predictable UUIDs, so
    # avoid colliding with guests other tests left defined
    cloner.set_clone_uuid(str(uuid.uuid4()))
    diskinfos = cloner.get_nonshare_diskinfos()
    assert len(diskinfos) == 2
    diskinfos[0].set_new_path(paths["new1"], False)
    diskinfos[1].set_new_path(paths["new2"], False)
    cloner.prepare()
    return conn, cloner, paths


@pytest.mark.parametrize("cancel_on", ["before", "update", "end"])
def test_clone_cancel_local(cancel_on):
    """
    Cancel before the clone starts, in the middle of the first disk, and
    after it finished. Each removes the new guest and all new files, and
    leaves the source disks alone.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        conn, cloner, paths = _build_local_cloner(tmpdir)
        assert cloner.is_cancelable()
        if cancel_on == "before":
            cloner.cancel()
        meter = _CancelMeter(cloner, cancel_on)

        with pytest.raises(CloneCancelled):
            cloner.start_duplicate(meter)

        assert cloner.was_cancelled
        assert not os.path.exists(paths["new1"])
        assert not os.path.exists(paths["new2"])
        assert os.path.getsize(paths["src1"]) == 25 * 1024 * 1024
        _assert_guest_gone(conn, "cancel-local-clone")
        if cancel_on == "update":
            # Copy stopped right after the chunk that cancelled, rather
            # than finishing the file and only then noticing. The second
            # disk was never started.
            assert meter.counts == {"start": 1, "update": 1, "end": 0}


def test_clone_cancel_keeps_existing_dest():
    """
    If the user chose to overwrite a file that already existed,
    cancel must not delete it
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        conn, cloner, paths = _build_local_cloner(tmpdir, existing_dest=True)

        with pytest.raises(CloneCancelled):
            cloner.start_duplicate(_CancelMeter(cloner, "update"))

        assert os.path.exists(paths["new1"])
        assert not os.path.exists(paths["new2"])
        _assert_guest_gone(conn, "cancel-local-clone")


def test_clone_not_cancelled():
    """
    Without a cancel, the clone completes as before
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        conn, cloner, paths = _build_local_cloner(tmpdir)
        cloner.start_duplicate(None)
        assert not cloner.was_cancelled
        assert os.path.getsize(paths["new1"]) == 25 * 1024 * 1024
        assert os.path.getsize(paths["new2"]) == 1024
        conn.lookupByName("cancel-local-clone").undefine()


@pytest.mark.parametrize("share_second_disk", [False, True])
def test_clone_cancel_managed(share_second_disk):
    """
    libvirt copies pool volumes in one call we can't interrupt, so a
    cancel is only noticed once the current disk is done. It must then
    remove the volumes it created and the new guest, including when
    the cancel arrived during the last disk.
    """
    conn = utils.URIs.openconn(utils.URIs.test_cancel)
    cloner = Cloner(conn, src_name="test")
    cloner.set_clone_name("cancel-managed-clone")
    cloner.set_clone_uuid(str(uuid.uuid4()))
    if share_second_disk:
        cloner.get_diskinfos()[1].set_share_requested()
    cloner.prepare()
    pool = conn.storagePoolLookupByName("pool-dir")
    before = sorted(pool.listVolumes())

    # With one disk left to copy, there is nothing cancel could skip
    assert cloner.is_cancelable() == (not share_second_disk)

    with pytest.raises(CloneCancelled):
        cloner.start_duplicate(_CancelMeter(cloner, "start"))

    assert cloner.was_cancelled
    assert sorted(pool.listVolumes()) == before
    _assert_guest_gone(conn, "cancel-managed-clone")
