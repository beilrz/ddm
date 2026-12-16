"""
Helpers to pass on donated data without holding it in memory as a whole.

The stored data is read from the database in pieces, decrypted chunk by chunk
and passed on as it is decrypted. The donated data itself is never parsed: it
is passed on as the JSON text that was donated.

The integrity of donated data can only be verified once all of it has been
decrypted. If the verification fails, the helpers raise a ValueError after
having passed on (most of) the data. Their output is built so that it is
recognizably incomplete in this case: the JSON is not closed and ZIP archives
are not completed (they lack their central directory and cannot be opened).
Responses that stream this output must therefore not be completed either,
which is what happens when the exception is raised while the response is
being sent.
"""
import io
import json
import zipfile
from contextlib import suppress

from django.db.models import Sum
from django.db.models.functions import Length
from rest_framework.utils.encoders import JSONEncoder

from ddm.apis.serializers import DataDonationSerializer, DataDonationStatusSerializer
from ddm.core.utils.encoding import repair_utf8_chunks
from ddm.logging.utils import log_server_exception


def to_json(value):
    """
    Returns the compact JSON representation of a value, as rendered by the
    REST framework (and previously by the donation download).
    """
    return json.dumps(
        value, cls=JSONEncoder, ensure_ascii=False, separators=(',', ':'))


def iter_donation_data(donation, decryptor, repairer=None):
    """
    Yields the donated data of a DataDonation (UTF-8 encoded JSON) in chunks.
    Invalid UTF-8 is repaired as when the data is parsed (see Utf8Repairer;
    pass a repairer to check afterwards whether this was necessary).

    Raises a ValueError after the last chunk if the data cannot be decrypted
    or fails the integrity check. The failure is logged for the project.
    """
    try:
        yield from repair_utf8_chunks(
            donation.iter_decrypted_data(decryptor), repairer)
    except ValueError as e:
        log_server_exception(donation.project, (
            'Donation Read Exception: The data of donation '
            f'{donation.pk} (blueprint {donation.blueprint_id}) could not be '
            'decrypted or failed the integrity check. The output it was '
            f'written to has been aborted. {e}'
        ))
        raise


def iter_serialized_donation(donation, decryptor):
    """
    Yields the JSON object that DataDonationSerializer creates for a
    DataDonation in chunks, with the donated data streamed (see
    iter_donation_data()).

    The donation should be loaded with select_related('participant') and
    defer('data').
    """
    fields = DataDonationSerializer.Meta.fields
    metadata = DataDonationStatusSerializer(donation).data
    before = fields[:fields.index('data')]
    after = fields[fields.index('data') + 1:]

    yield ('{' + ''.join(
        f'{to_json(field)}:{to_json(metadata[field])},' for field in before
    ) + '"data":').encode('utf-8')
    yield from iter_donation_data(donation, decryptor)
    yield (''.join(
        f',{to_json(field)}:{to_json(metadata[field])}' for field in after
    ) + '}').encode('utf-8')


def needs_zip64(donations, n_extra_bytes=0):
    """
    Returns whether the decrypted data of the given donations (queryset) may
    exceed the size up to which a ZIP file entry can be written without ZIP64
    extensions. Estimated from the size of the stored data, as decryption
    reduces the size by about a quarter (base64 encoding).
    """
    stored = donations.aggregate(total=Sum(Length('data')))['total'] or 0
    # Generous margin for the encryption header and the JSON around the data.
    estimate = stored * 3 // 4 + n_extra_bytes + 1024 * 1024
    return estimate >= zipfile.ZIP64_LIMIT


class _WriteBuffer(io.RawIOBase):
    """
    Unseekable file-like object that collects the data written to it until it
    is taken with pop().
    """
    def __init__(self):
        super().__init__()
        self._chunks = []
        self.discard = False

    def writable(self):
        return True

    def write(self, b):
        if not self.discard:
            self._chunks.append(bytes(b))
        return len(b)

    def pop(self):
        data = b''.join(self._chunks)
        self._chunks = []
        return data


def iter_zip(filename, chunks, force_zip64=False):
    """
    Yields a ZIP archive containing one file with the given name and content
    (an iterable of bytes) as it is being written.

    If the content raises an exception, the exception is propagated and the
    rest of the archive (including its central directory) is never yielded,
    so that the incomplete archive cannot be opened.

    Set force_zip64 if the content can be larger than 2 GiB.
    """
    buffer = _WriteBuffer()
    archive = zipfile.ZipFile(buffer, mode='w', compression=zipfile.ZIP_DEFLATED)
    entry = archive.open(filename, mode='w', force_zip64=force_zip64)
    try:
        for chunk in chunks:
            entry.write(chunk)
            data = buffer.pop()
            if data:
                yield data
        entry.close()
        archive.close()
    except BaseException:
        buffer.discard = True
        with suppress(Exception):
            entry.close()
            archive.close()
        raise
    yield buffer.pop()
