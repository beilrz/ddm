import base64
import binascii
import json

from io import BytesIO
from struct import pack

from django.db import models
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
        try:
            if decryptor:
                return decryptor.decrypt(self.data)
            else:
                return Decryption(secret, salt).decrypt(self.data)
        except ValueError as e:
            raise ValueError(f'Wrong secret, {e}')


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
        try:
            decoded = decrypted.decode('utf-8')
        except UnicodeDecodeError:
            # Do not fail on data that was stored with invalid UTF-8.
            decoded = decode_utf8_with_repair(decrypted)[0]
        return json.loads(decoded)
