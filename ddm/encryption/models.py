import base64
import binascii
import json

from io import BytesIO
from struct import pack

from django.db import models
from django.db.models.functions import Length, Substr
from django.views.decorators.debug import sensitive_variables

from Crypto.Cipher import PKCS1_OAEP, AES
from Crypto.Hash import HMAC
from Crypto.PublicKey import RSA
from Crypto.Random import get_random_bytes

from ddm.core.utils.encoding import decode_utf8_with_repair


# Number of bytes that are encrypted and encoded in one step. Must be a
# multiple of 3, so that the base64 output of consecutive chunks can be
# concatenated.
ENCRYPTION_CHUNK_SIZE = 3 * 1024 * 1024

# Number of bytes of stored (encrypted and base64 encoded) data that are read
# from the database in one query when the data is read in pieces.
STORED_DATA_PIECE_SIZE = 16 * 1024 * 1024

# Bytes that base64.encodebytes() inserts into its output, which previous
# versions used to encode the stored data.
_BASE64_WHITESPACE = b' \t\r\n'


def _decode_base64_pieces(pieces):
    """
    Decodes base64 encoded data that is provided as an iterable of pieces of
    arbitrary length and yields the decoded bytes piece by piece.

    Whitespace (e.g., the line breaks inserted by base64.encodebytes()) is
    ignored. Raises a ValueError (binascii.Error) if the data is incomplete.
    """
    rest = b''
    for piece in pieces:
        data = rest + bytes(piece).translate(None, _BASE64_WHITESPACE)
        n_complete = len(data) - len(data) % 4
        rest = data[n_complete:]
        if n_complete:
            yield binascii.a2b_base64(memoryview(data)[:n_complete])
    if rest:
        yield binascii.a2b_base64(rest)


class ModelWithEncryptedData(models.Model):

    class Meta:
        abstract = True

    @sensitive_variables()
    def save(self, *args, **kwargs):

        if 'encryptor' in kwargs:
            encryptor = kwargs.pop('encryptor')
        else:
            secret = kwargs['secret'] if 'secret' in kwargs else self.project.secret_key
            encryptor = Encryption(secret, self.project.get_salt(), self.project.public_key)

        # Prevent double encryption.
        try:
            self.data = encryptor.encrypt(self.data)
        except TypeError:
            pass
        super().save(*args, **kwargs)

    @sensitive_variables()
    def get_decrypted_data(self, secret, salt, decryptor=None):
        """
        Returns the decrypted and parsed data.

        If the data has not been loaded (i.e., the field 'data' was deferred),
        it is read from the database in pieces (see iter_stored_data()), so
        that it can be read regardless of how large it is. The parsed data is
        still held in memory as a whole.
        """
        try:
            if decryptor is None:
                decryptor = Decryption(secret, salt)
            if 'data' in self.get_deferred_fields():
                return Decryption.load_json(
                    b''.join(decryptor.decrypt_stream(self.iter_stored_data())))
            return decryptor.decrypt(self.data)
        except ValueError as e:
            raise ValueError(f'Wrong secret, {e}')

    @sensitive_variables()
    def iter_decrypted_data(self, decryptor):
        """
        Yields the decrypted data (the UTF-8 encoded JSON representation) in
        chunks, without holding the complete data in memory at any point.

        The integrity of the data can only be verified once all chunks have
        been decrypted: if verification fails (or the decryptor holds the wrong
        key), a ValueError is raised after the last chunk. Consumers that pass
        on chunks before must then discard what they passed on.
        """
        return decryptor.decrypt_stream(self.iter_stored_data())

    def iter_stored_data(self, piece_size=None):
        """
        Yields the stored (encrypted and base64 encoded) data in pieces of at
        most piece_size bytes (default: STORED_DATA_PIECE_SIZE).

        If the data has not been loaded (i.e., the field 'data' was deferred),
        the pieces are read from the database one at a time. This way, the
        complete value is never transferred at once, which the database may
        not be able to do: PostgreSQL, for example, cannot send a bytea value
        larger than 512 MiB, as its text representation would exceed 1 GiB.
        """
        if piece_size is None:
            piece_size = STORED_DATA_PIECE_SIZE
        if 'data' not in self.get_deferred_fields():
            data = memoryview(self.data)
            for start in range(0, len(data), piece_size):
                yield bytes(data[start:start + piece_size])
            return

        queryset = type(self)._base_manager.filter(pk=self.pk)
        length = queryset.annotate(
            stored_length=Length('data')
        ).values_list('stored_length', flat=True).get()
        # Positions in SQL are 1-based.
        for start in range(1, length + 1, piece_size):
            piece = queryset.annotate(
                piece=Substr('data', start, piece_size, output_field=models.BinaryField())
            ).values_list('piece', flat=True).get()
            yield bytes(piece)


class PRNG(object):
    def __init__(self, seed):
        self.index = 0
        self.seed = seed
        self.buffer = b""

    def __call__(self, n):
        while len(self.buffer) < n:
            self.buffer += HMAC.new(self.seed + pack("<I", self.index)).digest()
            self.index += 1
        result, self.buffer = self.buffer[:n], self.buffer[n:]
        return result


class AsyncSyncCrypto:
    @staticmethod
    def get_public_key(secret, salt):
        return Encryption.get_rsa(secret, salt).publickey().exportKey()

    @staticmethod
    def get_rsa(secret, salt):
        if secret is None:
            raise ValueError('secret is None.')
        if salt is None:
            raise ValueError('salt is None.')
        seed_128 = HMAC.new(bytes(secret, 'utf-8') + bytes(salt, 'utf-8')).digest()
        return RSA.generate(2048, randfunc=PRNG(seed_128))


class Encryption(AsyncSyncCrypto):

    def __init__(self, secret=None, salt=None, public=None):
        if public:
            self.public_key = public
        else:
            self.public_key = self.get_public_key(secret, salt)

    def encrypt(self, value):
        """
        Save encrypted data to the database, either use a supplied 'public_key'
        or generate the material dynamically.
        """
        data = memoryview(bytes(json.dumps(value), 'utf-8'))
        chunks = (
            data[i:i + ENCRYPTION_CHUNK_SIZE]
            for i in range(0, len(data), ENCRYPTION_CHUNK_SIZE)
        )
        return self.encrypt_stream(chunks)

    def encrypt_stream(self, chunks):
        """
        Encrypts data that is provided as an iterable of bytes-like chunks,
        without ever holding the complete plaintext or more than one chunk of
        intermediate data in memory.

        The chunks must add up to the UTF-8 encoded JSON representation of the
        data, as this is what Decryption.decrypt() expects.

        Returns the base64 encoded payload consisting of the encrypted session
        key, the nonce, the tag and the encrypted data. This is the layout that
        Decryption.decrypt() reads.
        """
        rsa_key = RSA.importKey(self.public_key)
        session_key = get_random_bytes(16)
        cipher_aes = AES.new(session_key, AES.MODE_EAX)

        # The tag is stored in front of the encrypted data but is only known
        # once all data has been encrypted. As base64 encodes groups of 3
        # bytes, the first few bytes of encrypted data that share a group with
        # the header are held back and encoded together with the header.
        header_length = rsa_key.size_in_bytes() + len(cipher_aes.nonce) + 16
        n_lead = -header_length % 3
        lead = b''

        encoded = []
        pending = b''
        for chunk in chunks:
            pending += cipher_aes.encrypt(chunk)
            if len(lead) < n_lead:
                n_missing = n_lead - len(lead)
                lead += pending[:n_missing]
                pending = pending[n_missing:]
            n_complete = len(pending) - len(pending) % 3
            encoded.append(binascii.b2a_base64(pending[:n_complete], newline=False))
            pending = pending[n_complete:]
        encoded.append(binascii.b2a_base64(pending, newline=False))

        encrypted_session_key = PKCS1_OAEP.new(rsa_key).encrypt(session_key)
        header = encrypted_session_key + cipher_aes.nonce + cipher_aes.digest()
        encoded.insert(0, binascii.b2a_base64(header + lead, newline=False))
        return b''.join(encoded)


class Decryption(AsyncSyncCrypto):

    def __init__(self, secret, salt):
        self.rsa = self.get_rsa(secret, salt)

    def decrypt(self, value):
        """
        Fetch encrypted data from the database, try to decode the stored data,
        None if decryption fails.
        """
        value_bytes = BytesIO(base64.decodebytes(value))
        encrypted_session_key = value_bytes.read(self.rsa.size_in_bytes())
        nonce = value_bytes.read(16)
        tag = value_bytes.read(16)
        cipher_data = value_bytes.read()
        session_key = PKCS1_OAEP.new(self.rsa).decrypt(encrypted_session_key)
        cipher_aes = AES.new(session_key, AES.MODE_EAX, nonce)
        decrypted = cipher_aes.decrypt_and_verify(cipher_data, tag)
        return self.load_json(decrypted)

    @staticmethod
    def load_json(decrypted):
        """ Parses decrypted data (UTF-8 encoded JSON). """
        try:
            decoded = decrypted.decode('utf-8')
        except UnicodeDecodeError:
            # Do not fail on data that was stored with invalid UTF-8.
            decoded = decode_utf8_with_repair(decrypted)[0]
        return json.loads(decoded)

    def decrypt_stream(self, pieces):
        """
        Decrypts data that is provided as an iterable of pieces of the stored
        value (i.e., the base64 encoded payload created by
        Encryption.encrypt_stream() or Encryption.encrypt()) and yields the
        decrypted data in chunks.

        Only one piece and the chunk decrypted from it are held in memory at a
        time. The authentication tag is verified after the last chunk has been
        yielded: if the data was altered (or the key is wrong), a ValueError
        is raised at this point, i.e., after all chunks have been yielded.
        """
        decoded_pieces = _decode_base64_pieces(pieces)
        key_length = self.rsa.size_in_bytes()
        header_length = key_length + 16 + 16

        header = b''
        for decoded in decoded_pieces:
            header += decoded
            if len(header) >= header_length:
                break
        if len(header) < header_length:
            raise ValueError('Encrypted data is incomplete.')

        encrypted_session_key = header[:key_length]
        nonce = header[key_length:key_length + 16]
        tag = header[key_length + 16:header_length]
        session_key = PKCS1_OAEP.new(self.rsa).decrypt(encrypted_session_key)
        cipher_aes = AES.new(session_key, AES.MODE_EAX, nonce)

        if len(header) > header_length:
            yield cipher_aes.decrypt(header[header_length:])
        del header
        for decoded in decoded_pieces:
            yield cipher_aes.decrypt(decoded)
        cipher_aes.verify(tag)
