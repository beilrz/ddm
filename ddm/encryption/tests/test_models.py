import base64
import binascii
import json
from unittest import mock

from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.PublicKey import RSA
from Crypto.Random import get_random_bytes

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ddm.datadonation.models import DataDonation, DonationBlueprint
from ddm.encryption.models import Encryption, Decryption
from ddm.participation.models import Participant
from ddm.projects.models import DonationProject, ResearchProfile
from ddm.questionnaire.models import QuestionnaireResponse


User = get_user_model()


class TestEncryptedFieldIsolated(TestCase):
    def test_encrypt_decrypt(self):
        text = 'test_string'
        enc = Encryption(secret='foo', salt='bar')
        enc_text = enc.encrypt(text)
        dec = Decryption(secret='foo', salt='bar')
        self.assertNotEqual(text, enc_text)
        self.assertEqual(text, dec.decrypt(enc_text))

    def test_encrypt_decrypt_explicit_public(self):
        text = 'test_string'
        dec = Decryption(secret='foo', salt='bar')
        pub = Encryption.get_public_key(secret='foo', salt='bar')
        enc_text = Encryption(public=pub).encrypt(text)
        self.assertNotEqual(text, enc_text)
        self.assertEqual(text, dec.decrypt(enc_text))

    def test_decrypt_data_encrypted_with_previous_implementation(self):
        """
        Data stored before the introduction of chunked encryption (base64
        encoded with line breaks) must still be decryptable.
        """
        data = {'some_data': 'some_value', 'more_data': 200 * 'ä😀'}
        session_key = get_random_bytes(16)
        cipher_aes = AES.new(session_key, AES.MODE_EAX)
        cipher_data, tag = cipher_aes.encrypt_and_digest(bytes(json.dumps(data), 'utf-8'))
        public_key = Encryption.get_public_key(secret='foo', salt='bar')
        encrypted_session_key = PKCS1_OAEP.new(RSA.importKey(public_key)).encrypt(session_key)
        legacy_value = base64.encodebytes(encrypted_session_key + cipher_aes.nonce + tag + cipher_data)

        self.assertIn(b'\n', legacy_value)
        self.assertEqual(data, Decryption(secret='foo', salt='bar').decrypt(legacy_value))

    def test_encrypt_stream(self):
        enc = Encryption(secret='foo', salt='bar')
        dec = Decryption(secret='foo', salt='bar')
        data = [{'title': f'entry {i}', 'text': 'ä😀 text'} for i in range(50)]
        raw = json.dumps(data, ensure_ascii=False).encode('utf-8')

        for chunk_size in [1, 2, 3, 4, 7, 1000, len(raw)]:
            with self.subTest(chunk_size=chunk_size):
                chunks = [raw[i:i + chunk_size] for i in range(0, len(raw), chunk_size)]
                encrypted = enc.encrypt_stream(iter(chunks))
                self.assertNotIn(raw[:20], encrypted)
                self.assertEqual(data, dec.decrypt(encrypted))

    def test_decrypt_data_stored_with_invalid_utf8(self):
        """
        Data that was stored with invalid UTF-8 must not make the decryption
        fail: Separately encoded surrogates are joined and other invalid bytes
        are replaced.
        """
        enc = Encryption(secret='foo', salt='bar')
        dec = Decryption(secret='foo', salt='bar')
        raw = b'["emoji \xed\xa0\xbd\xed\xb8\x80", "invalid \xff"]'
        self.assertEqual(['emoji 😀', 'invalid \ufffd'], dec.decrypt(enc.encrypt_stream([raw])))

    def test_encrypt_stream_short_or_empty_input(self):
        enc = Encryption(secret='foo', salt='bar')
        dec = Decryption(secret='foo', salt='bar')
        for raw in [b'[]', b'1', b'""']:
            with self.subTest(raw=raw):
                self.assertEqual(json.loads(raw), dec.decrypt(enc.encrypt_stream([raw])))

        # Nothing to decrypt results in an empty string, which is not valid JSON.
        with self.assertRaises(ValueError):
            dec.decrypt(enc.encrypt_stream([]))

    def test_encrypt_stream_with_header_length_not_divisible_by_three(self):
        """
        The header of a 1024 bit RSA key is 160 bytes long, so that header and
        encrypted data cannot be base64 encoded independently of each other.
        """
        rsa_key = RSA.generate(1024)
        enc = Encryption(public=rsa_key.publickey().exportKey())
        dec = Decryption.__new__(Decryption)
        dec.rsa = rsa_key

        for raw in [b'[]', b'[1]', b'[12]', b'[123, 456, "abc"]']:
            for chunk_size in [1, 2, 5]:
                with self.subTest(raw=raw, chunk_size=chunk_size):
                    chunks = [raw[i:i + chunk_size] for i in range(0, len(raw), chunk_size)]
                    self.assertEqual(json.loads(raw), dec.decrypt(enc.encrypt_stream(chunks)))


def split(value, size):
    """ Splits bytes into pieces of the given size. """
    return [value[i:i + size] for i in range(0, len(value), size)]


def legacy_encrypt(data, secret='foo', salt='bar'):
    """
    Encrypts data as versions before chunked encryption did (base64 encoded
    with line breaks).
    """
    session_key = get_random_bytes(16)
    cipher_aes = AES.new(session_key, AES.MODE_EAX)
    cipher_data, tag = cipher_aes.encrypt_and_digest(bytes(json.dumps(data), 'utf-8'))
    public_key = Encryption.get_public_key(secret=secret, salt=salt)
    encrypted_session_key = PKCS1_OAEP.new(RSA.importKey(public_key)).encrypt(session_key)
    return base64.encodebytes(encrypted_session_key + cipher_aes.nonce + tag + cipher_data)


class TestStreamDecryption(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enc = Encryption(secret='foo', salt='bar')
        cls.dec = Decryption(secret='foo', salt='bar')
        data = [{'title': f'entry {i}', 'text': 'ä😀 text'} for i in range(200)]
        cls.raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
        cls.stored = cls.enc.encrypt_stream(split(cls.raw, 100))

    def test_decrypt_stream_in_pieces_of_any_size(self):
        for piece_size in [1, 3, 4, 7, 100, 4096, len(self.stored)]:
            with self.subTest(piece_size=piece_size):
                decrypted = b''.join(self.dec.decrypt_stream(split(self.stored, piece_size)))
                self.assertEqual(self.raw, decrypted)

    def test_decrypt_stream_yields_data_in_chunks(self):
        chunks = list(self.dec.decrypt_stream(split(self.stored, 1000)))
        self.assertGreater(len(chunks), 1)
        self.assertEqual(self.raw, b''.join(chunks))

    def test_decrypt_stream_data_encrypted_with_previous_implementation(self):
        data = {'some_data': 'some_value', 'more_data': 200 * 'ä😀'}
        legacy_value = legacy_encrypt(data)
        self.assertIn(b'\n', legacy_value)
        for piece_size in [5, 76, 77, len(legacy_value)]:
            with self.subTest(piece_size=piece_size):
                decrypted = b''.join(self.dec.decrypt_stream(split(legacy_value, piece_size)))
                self.assertEqual(data, json.loads(decrypted))

    def test_decrypt_stream_raises_after_last_chunk_if_data_was_altered(self):
        payload = bytearray(binascii.a2b_base64(self.stored))
        payload[-100] ^= 1
        altered = binascii.b2a_base64(bytes(payload), newline=False)

        chunks = []
        with self.assertRaises(ValueError):
            for chunk in self.dec.decrypt_stream(split(altered, 512)):
                chunks.append(chunk)
        # All data was passed on before the alteration was detected.
        self.assertEqual(len(self.raw), len(b''.join(chunks)))

    def test_decrypt_stream_with_wrong_key_raises(self):
        wrong = Decryption(secret='wrong', salt='bar')
        with self.assertRaises(ValueError):
            list(wrong.decrypt_stream(split(self.stored, 512)))

    def test_decrypt_stream_with_incomplete_data_raises(self):
        for length in [0, 40, 400, len(self.stored) - 1]:
            with self.subTest(length=length):
                with self.assertRaises(ValueError):
                    list(self.dec.decrypt_stream(split(self.stored[:length], 64)))


@override_settings(DDM_SETTINGS={'EMAIL_PERMISSION_CHECK':  r'.*(\.|@)mail\.com$', })
class TestModelEncryption(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        base_user = User.objects.create_user(**{
            'username': 'owner', 'password': '123', 'email': 'owner@mail.com'
        })
        base_profile = ResearchProfile.objects.create(user=base_user)

        cls.base_project = DonationProject.objects.create(
            name='Base Project', slug='base', owner=base_profile)

        cls.alt_project = DonationProject.objects.create(
            name='Test Project Custom',
            slug='test-project-custom',
            super_secret=True,
            secret_key='test1234',
            owner=base_profile
        )

        cls.base_blueprint = DonationBlueprint.objects.create(
            project=cls.base_project,
            name='donation blueprint',
            expected_fields='"a", "b"',
            file_uploader=None
        )
        cls.alt_blueprint = DonationBlueprint.objects.create(
            project=cls.alt_project,
            name='donation blueprint',
            expected_fields='"a", "b"',
            file_uploader=None
        )

        cls.base_participant = Participant.objects.create(
            project=cls.base_project,
            start_time=timezone.now()
        )
        cls.alt_participant = Participant.objects.create(
            project=cls.alt_project,
            start_time=timezone.now()
        )

        cls.raw_data_short = '{"some_data": "some_value"}'
        cls.raw_data_long = '{' + 100*'"some_data": "some_value",' + '}'

    def test_data_donation_encryption_default(self):
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                dd = DataDonation.objects.create(
                    project=self.base_project,
                    blueprint=self.base_blueprint,
                    participant=self.base_participant,
                    consent=True,
                    status='some status',
                    data=raw_data
                )
                self.assertNotEqual(raw_data, dd.data)
                self.assertEqual(raw_data, dd.get_decrypted_data(secret=dd.project.secret_key, salt=dd.project.get_salt()))

    def test_questionnaire_response_encryption_default(self):
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                qr = QuestionnaireResponse.objects.create(
                    project=self.base_project,
                    participant=self.base_participant,
                    data=raw_data
                )
                self.assertNotEqual(raw_data, qr.data)
                self.assertEqual(raw_data, qr.get_decrypted_data(secret=qr.project.secret_key, salt=qr.project.get_salt()))

    def test_data_donation_encryption_super_secret(self):
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                dd = DataDonation.objects.create(
                    project=self.alt_project,
                    blueprint=self.alt_blueprint,
                    participant=self.alt_participant,
                    consent=True,
                    status='some status',
                    data=raw_data,
                )
                self.assertNotEqual(raw_data, dd.data)
                with self.assertRaises(ValueError):
                    dd.get_decrypted_data(secret='invalidSecret1234', salt=dd.project.get_salt())
                self.assertEqual(raw_data, dd.get_decrypted_data(secret='test1234', salt=dd.project.get_salt()))

    def test_questionnaire_response_encryption_super_secret(self):
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                qr = QuestionnaireResponse.objects.create(
                    project=self.alt_project,
                    participant=self.alt_participant,
                    data=raw_data
                )
                self.assertNotEqual(raw_data, qr.data)
                with self.assertRaises(ValueError):
                    qr.get_decrypted_data(secret='invalidSecret1234', salt=qr.project.get_salt())
                self.assertEqual(raw_data, qr.get_decrypted_data(secret='test1234', salt=qr.project.get_salt()))

    def test_data_donation_encryption_with_provided_encryptor(self):
        encryptor = Encryption(secret=self.base_project.secret_key, salt=self.base_project.get_salt())
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                dd = DataDonation(
                    project=self.base_project,
                    blueprint=self.base_blueprint,
                    participant=self.base_participant,
                    consent=True,
                    status='some status',
                    data=raw_data
                )
                dd.save(encryptor=encryptor)
                self.assertNotEqual(raw_data, dd.data)
                self.assertEqual(raw_data, dd.get_decrypted_data(secret=dd.project.secret_key, salt=dd.project.get_salt()))

    def test_data_donation_decryption_with_provided_decryptor(self):
        decryptor = Decryption(secret=self.base_project.secret_key, salt=self.base_project.get_salt())
        for raw_data in [self.raw_data_short, self.raw_data_long]:
            with self.subTest(raw_data=raw_data):
                dd = DataDonation.objects.create(
                    project=self.base_project,
                    blueprint=self.base_blueprint,
                    participant=self.base_participant,
                    consent=True,
                    status='some status',
                    data=raw_data
                )
                self.assertNotEqual(raw_data, dd.data)
                self.assertEqual(raw_data, dd.get_decrypted_data(secret=None, salt=None, decryptor=decryptor))

    def test_model_with_encryption_double_save(self):
        dd = DataDonation.objects.create(
            project=self.base_project,
            blueprint=self.base_blueprint,
            participant=self.base_participant,
            consent=True,
            status='some status',
            data=self.raw_data_long
        )
        dd.consent = False
        dd.save()
        self.assertFalse(dd.consent)


    def create_donation(self, project, data):
        blueprint = self.base_blueprint if project == self.base_project else self.alt_blueprint
        participant = self.base_participant if project == self.base_project else self.alt_participant
        return DataDonation.objects.create(
            project=project, blueprint=blueprint, participant=participant,
            consent=True, status='some status', data=data)

    def test_iter_stored_data_reads_deferred_data_in_pieces(self):
        dd = self.create_donation(self.base_project, self.raw_data_long)
        stored = bytes(DataDonation.objects.get(pk=dd.pk).data)
        deferred = DataDonation.objects.defer('data').get(pk=dd.pk)

        with mock.patch('ddm.encryption.models.STORED_DATA_PIECE_SIZE', 50), \
                CaptureQueriesContext(connection) as queries:
            pieces = list(deferred.iter_stored_data())

        self.assertEqual(stored, b''.join(pieces))
        self.assertTrue(all(len(piece) <= 50 for piece in pieces))
        self.assertGreater(len(pieces), 10)
        # One query for the length and one per piece.
        self.assertEqual(1 + len(pieces), len(queries.captured_queries))
        self.assertIn('data', deferred.get_deferred_fields())

    def test_iter_stored_data_of_loaded_data(self):
        dd = self.create_donation(self.base_project, self.raw_data_long)
        loaded = DataDonation.objects.get(pk=dd.pk)
        with CaptureQueriesContext(connection) as queries:
            pieces = list(loaded.iter_stored_data(piece_size=50))
        self.assertEqual(bytes(loaded.data), b''.join(pieces))
        self.assertEqual(0, len(queries.captured_queries))

    def test_get_decrypted_data_of_deferred_data(self):
        for project, secret in [(self.base_project, self.base_project.secret_key),
                                (self.alt_project, 'test1234')]:
            with self.subTest(project=project.name):
                dd = self.create_donation(project, self.raw_data_long)
                deferred = DataDonation.objects.defer('data').get(pk=dd.pk)
                with mock.patch('ddm.encryption.models.STORED_DATA_PIECE_SIZE', 50):
                    self.assertEqual(
                        self.raw_data_long,
                        deferred.get_decrypted_data(secret=secret, salt=project.get_salt()))
                    with self.assertRaises(ValueError):
                        deferred.get_decrypted_data(secret='invalidSecret1234', salt=project.get_salt())
                self.assertIn('data', deferred.get_deferred_fields())

    def test_iter_decrypted_data(self):
        dd = self.create_donation(self.base_project, self.raw_data_long)
        deferred = DataDonation.objects.defer('data').get(pk=dd.pk)
        decryptor = Decryption(self.base_project.secret_key, self.base_project.get_salt())
        with mock.patch('ddm.encryption.models.STORED_DATA_PIECE_SIZE', 50):
            decrypted = b''.join(deferred.iter_decrypted_data(decryptor))
        self.assertEqual(json.dumps(self.raw_data_long).encode('utf-8'), decrypted)

    def test_iter_decrypted_data_stored_with_previous_implementation(self):
        data = ['some_data', 300 * 'ä😀']
        dd = self.create_donation(self.base_project, data)
        DataDonation.objects.filter(pk=dd.pk).update(data=legacy_encrypt(
            data, self.base_project.secret_key, self.base_project.get_salt()))
        deferred = DataDonation.objects.defer('data').get(pk=dd.pk)
        decryptor = Decryption(self.base_project.secret_key, self.base_project.get_salt())
        with mock.patch('ddm.encryption.models.STORED_DATA_PIECE_SIZE', 33):
            decrypted = b''.join(deferred.iter_decrypted_data(decryptor))
        self.assertEqual(data, json.loads(decrypted))
