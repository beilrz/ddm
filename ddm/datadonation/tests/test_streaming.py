import io
import json
import zipfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ddm.apis.serializers import DataDonationSerializer
from ddm.datadonation.models import DataDonation, DonationBlueprint
from ddm.datadonation.streaming import (
    iter_serialized_donation, iter_zip, needs_zip64, to_json
)
from ddm.encryption.models import Decryption
from ddm.participation.models import Participant
from ddm.projects.models import DonationProject, ResearchProfile


class TestIterZip(SimpleTestCase):
    def test_complete_archive(self):
        chunks = [b'[', 1000 * b'"some data",', b'"end"]']
        content = b''.join(iter_zip('data.json', chunks))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(['data.json'], archive.namelist())
            self.assertIsNone(archive.testzip())
            self.assertEqual(b''.join(chunks), archive.read('data.json'))

    def test_complete_archive_with_zip64(self):
        content = b''.join(iter_zip('data.json', [b'[1, 2]'], force_zip64=True))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(b'[1, 2]', archive.read('data.json'))

    def test_archive_is_not_completed_if_content_fails(self):
        def failing_content():
            yield b'[' + 1000 * b'"some data",'
            raise ValueError('MAC check failed')

        received = []
        with self.assertRaises(ValueError):
            for chunk in iter_zip('data.json', failing_content()):
                received.append(chunk)
        with self.assertRaises(zipfile.BadZipFile):
            zipfile.ZipFile(io.BytesIO(b''.join(received)))

    def test_archive_is_not_completed_if_not_consumed_completely(self):
        content = iter_zip('data.json', iter([b'[1,', b'2]']))
        next(content)
        content.close()  # e.g., the client disconnected


class TestSerializedDonation(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(
            username='owner', password='123', email='owner@mail.com')
        cls.project = DonationProject.objects.create(
            name='Project', slug='project', owner=ResearchProfile.objects.create(user=user))
        blueprint = DonationBlueprint.objects.create(
            project=cls.project, name='Blueprint', expected_fields='"a"')
        participant = Participant.objects.create(
            project=cls.project, start_time=timezone.now())
        cls.data = [{'title': 'ä😀 "quoted" \\ text', 'n': 1.5}, None, True]
        DataDonation.objects.create(
            project=cls.project, blueprint=blueprint, participant=participant,
            consent=True, status='success', data=cls.data)

    def test_iter_serialized_donation_matches_serializer(self):
        decryptor = Decryption(self.project.secret_key, self.project.get_salt())
        donation = DataDonation.objects.select_related('participant').get()
        expected = DataDonationSerializer(donation, decryptor=decryptor).data

        deferred = DataDonation.objects.select_related('participant').defer('data').get()
        streamed = b''.join(iter_serialized_donation(deferred, decryptor))
        parsed = json.loads(streamed)

        self.assertEqual(dict(expected), parsed)
        self.assertEqual(list(expected.keys()), list(parsed.keys()))
        self.assertEqual(self.data, parsed['data'])

    def test_needs_zip64(self):
        donations = DataDonation.objects.all()
        self.assertFalse(needs_zip64(donations))
        with mock.patch('zipfile.ZIP64_LIMIT', 1024 * 1024):
            self.assertTrue(needs_zip64(donations))

    def test_to_json(self):
        self.assertEqual('{"a":"ä","b":[1,2]}', to_json({'a': 'ä', 'b': [1, 2]}))
