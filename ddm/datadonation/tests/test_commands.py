import csv
import hashlib
import json
import os
import tempfile
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone

from ddm.datadonation.models import DataDonation, DonationBlueprint
from ddm.datadonation.tests.helpers import alter_stored_data
from ddm.logging.models import EventLogEntry
from ddm.participation.models import Participant
from ddm.projects.models import DonationProject, ResearchProfile


class TestExportDonations(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(
            username='owner', password='123', email='owner@mail.com')
        profile = ResearchProfile.objects.create(user=user)
        cls.project = DonationProject.objects.create(
            name='Project', slug='project', owner=profile)
        cls.project_secret = DonationProject.objects.create(
            name='Secret', slug='secret', owner=profile,
            super_secret=True, secret_key='secret_key')

        cls.blueprint_a = DonationBlueprint.objects.create(
            project=cls.project, name='Blueprint A', expected_fields='"a"')
        cls.blueprint_b = DonationBlueprint.objects.create(
            project=cls.project, name='Blueprint B', expected_fields='"a"')
        cls.participant_1 = Participant.objects.create(
            project=cls.project, start_time=timezone.now())
        cls.participant_2 = Participant.objects.create(
            project=cls.project, start_time=timezone.now())

        cls.data = {
            (cls.participant_1.pk, cls.blueprint_a.pk): [{'title': 'ä😀'}, {'title': 'b'}],
            (cls.participant_1.pk, cls.blueprint_b.pk): [1, 2, 3],
            (cls.participant_2.pk, cls.blueprint_a.pk): [],
        }
        for (participant_pk, blueprint_pk), data in cls.data.items():
            DataDonation.objects.create(
                project=cls.project, blueprint_id=blueprint_pk,
                participant_id=participant_pk, consent=True, status='success',
                data=data)

        blueprint_secret = DonationBlueprint.objects.create(
            project=cls.project_secret, name='Blueprint', expected_fields='"a"')
        participant_secret = Participant.objects.create(
            project=cls.project_secret, start_time=timezone.now())
        DataDonation.objects.create(
            project=cls.project_secret, blueprint=blueprint_secret,
            participant=participant_secret, consent=False, status='success',
            data=['secret data'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, 'export')

    def tearDown(self):
        self.tmp.cleanup()

    def export(self, project):
        return call_command(
            'export_donations', project.url_id, self.output,
            stdout=StringIO(), stderr=StringIO())

    def read_rows(self):
        with open(os.path.join(self.output, 'donations.csv'), encoding='utf-8') as f:
            return list(csv.DictReader(f))

    def read_checksums(self):
        with open(os.path.join(self.output, 'SHA256SUMS'), encoding='utf-8') as f:
            return dict(reversed(line.rstrip('\n').split('  ', 1)) for line in f)

    def test_export(self):
        with mock.patch('ddm.encryption.models.STORED_DATA_PIECE_SIZE', 16):
            self.export(self.project)

        rows = self.read_rows()
        checksums = self.read_checksums()
        self.assertEqual(3, len(rows))
        self.assertEqual(3, len(checksums))
        for row in rows:
            donation = DataDonation.objects.get(pk=row['donation_id'])
            self.assertEqual(
                f'data/{donation.participant.external_id}/'
                f'donation_{donation.pk}_blueprint_{donation.blueprint_id}.json',
                row['file'])
            self.assertEqual(donation.participant.external_id, row['participant'])
            self.assertEqual(donation.blueprint.name, row['blueprint_name'])
            self.assertEqual('', row['error'])

            with open(os.path.join(self.output, row['file']), 'rb') as f:
                content = f.read()
            expected = self.data[(donation.participant_id, donation.blueprint_id)]
            self.assertEqual(expected, json.loads(content))
            self.assertEqual(str(len(content)), row['size_bytes'])
            self.assertEqual(hashlib.sha256(content).hexdigest(), row['sha256'])
            self.assertEqual(row['sha256'], checksums[row['file']])

        self.assertTrue(EventLogEntry.objects.filter(
            project=self.project, description='Donations exported.').exists())

    def test_export_fails_for_altered_donation(self):
        altered = DataDonation.objects.get(
            participant=self.participant_1, blueprint=self.blueprint_b)
        alter_stored_data(altered)

        with self.assertRaises(CommandError):
            self.export(self.project)

        rows = {int(row['donation_id']): row for row in self.read_rows()}
        self.assertEqual(3, len(rows))
        self.assertIn('integrity check failed', rows[altered.pk]['error'])
        self.assertEqual('', rows[altered.pk]['file'])
        # The other donations are exported nonetheless; nothing is left of
        # the altered one.
        self.assertEqual(2, len(self.read_checksums()))
        exported = []
        for root, _, files in os.walk(os.path.join(self.output, 'data')):
            exported += files
        self.assertEqual(2, len(exported))
        self.assertFalse(any(f.endswith('.partial') for f in exported))

    def test_export_super_secret_project(self):
        with mock.patch('getpass.getpass', return_value='secret_key'):
            self.export(self.project_secret)
        rows = self.read_rows()
        self.assertEqual(1, len(rows))
        with open(os.path.join(self.output, rows[0]['file']), 'rb') as f:
            self.assertEqual(['secret data'], json.loads(f.read()))

    def test_export_super_secret_project_with_wrong_secret(self):
        with mock.patch('getpass.getpass', return_value='wrong'):
            with self.assertRaisesMessage(CommandError, 'secret is incorrect'):
                self.export(self.project_secret)

    def test_export_to_non_empty_directory_fails(self):
        os.makedirs(self.output)
        open(os.path.join(self.output, 'existing'), 'w').close()
        with self.assertRaisesMessage(CommandError, 'not an empty directory'):
            self.export(self.project)

    def test_export_of_unknown_project_fails(self):
        with self.assertRaisesMessage(CommandError, 'does not exist'):
            call_command('export_donations', 'unknown', self.output)
