#
# Copyright 2008-2009, 2013-2014 Red Hat, Inc.
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

from .device import Device
from ..xmlbuilder import XMLBuilder, XMLProperty, XMLChildProperty


class _Codec(XMLBuilder):
    """
    Class for generating <sound> child <codec> XML
    """

    XML_NAME = "codec"

    type = XMLProperty("./@type")


class DeviceSound(Device):
    XML_NAME = "sound"

    model = XMLProperty("./@model")
    codecs = XMLChildProperty(_Codec)
    audio_id = XMLProperty("./audio/@id")
    multichannel = XMLProperty("./@multichannel", is_yesno=True)
    streams = XMLProperty("./@streams")

    ##################
    # Default config #
    ##################

    @staticmethod
    def default_model(guest):
        """
        Return the default sound model for the guest, or None if libvirt
        explicitly reports that no sound model is supported.
        """
        preferred = ["ich9", "ich6"] if guest.defaults_to_pcie() else ["ich6", "ich9"]
        preferred += ["ich7", "ac97", "usb", "virtio"]

        models = guest.lookup_domcaps().supported_sound_models()
        if models is None:
            # libvirt doesn't report sound models: keep the old behavior
            return preferred[0]
        if not models:
            # libvirt explicitly reports no usable sound model
            return None

        # libvirt lists models in its enum order, which isn't a preference
        # order. Pick the most preferred reported model; min() is stable, so
        # if none of them is preferred, the first reported model is used.
        def _rank(model):
            return preferred.index(model) if model in preferred else len(preferred)

        return min(models, key=_rank)

    def set_defaults(self, guest):
        if not self.model:
            self.model = self.default_model(guest)
            if not self.model:
                raise ValueError(_("No sound device model is supported for this guest"))
