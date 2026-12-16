import binascii
import json

from ddm.datadonation.models import DataDonation


def alter_stored_data(donation, position=-20):
    """
    Flips one bit of the encrypted data stored for a donation (by default
    close to its end), so that it fails the integrity check.
    """
    stored = bytes(DataDonation.objects.get(pk=donation.pk).data)
    payload = bytearray(binascii.a2b_base64(stored))
    payload[position] ^= 1
    DataDonation.objects.filter(pk=donation.pk).update(
        data=binascii.b2a_base64(bytes(payload), newline=False))


def consume_streaming_response(response):
    """
    Consumes a streaming response as a client would.

    Returns:
        tuple: The content received and the exception that aborted sending
            (or None if the response was sent completely).
    """
    chunks = []
    try:
        for chunk in response.streaming_content:
            chunks.append(chunk)
    except Exception as e:
        return b''.join(chunks), e
    return b''.join(chunks), None


def streamed_json(response):
    """ Returns the parsed content of a completely sent streaming response. """
    content, error = consume_streaming_response(response)
    if error is not None:
        raise error
    return json.loads(content)
