import csv
import getpass
import hashlib
import os

from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables

from ddm.core.utils.encoding import Utf8Repairer
from ddm.datadonation.models import DataDonation
from ddm.datadonation.streaming import iter_donation_data
from ddm.encryption.models import Decryption, Encryption
from ddm.logging.models import EventLogEntry
from ddm.projects.models import DonationProject


CSV_FIELDS = [
    'donation_id', 'participant', 'blueprint_id', 'blueprint_name',
    'time_submitted', 'status', 'consent', 'file', 'size_bytes', 'sha256',
    'utf8_repaired', 'error',
]


class Command(BaseCommand):
    help = (
        'Exports the decrypted donated data of a project to a directory: one '
        'JSON file per donation, an overview (donations.csv) and the checksums '
        'of all files (SHA256SUMS, can be verified with "sha256sum -c"). '
        'Donations are read in pieces and written as they are decrypted, so '
        'that donations of any size can be exported without holding them in '
        'memory. A donation that fails the integrity check is not written '
        '(its error is listed in donations.csv) and the command fails.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            'project', help='The URL ID of the project (as used in the project URLs).')
        parser.add_argument(
            'output', help='The directory to write to. Must not exist or be empty.')

    def handle(self, *args, **options):
        try:
            project = DonationProject.objects.get(url_id=options['project'])
        except DonationProject.DoesNotExist:
            raise CommandError(f'Project "{options["project"]}" does not exist.')

        output = options['output']
        if os.path.exists(output) and (not os.path.isdir(output) or os.listdir(output)):
            raise CommandError(f'"{output}" exists and is not an empty directory.')

        decryptor = self.get_decryptor(project)
        donations = DataDonation.objects.filter(project=project).select_related(
            'participant', 'blueprint').defer('data').order_by('participant_id', 'pk')

        os.makedirs(output, exist_ok=True)
        rows = []
        for donation in donations:
            row = self.export_donation(donation, decryptor, output)
            rows.append(row)
            if row['error']:
                self.stderr.write(f'Donation {donation.pk}: {row["error"]}')
            else:
                self.stdout.write(f'Donation {donation.pk}: {row["file"]} ({row["size_bytes"]} bytes)')

        with open(os.path.join(output, 'donations.csv'), 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        with open(os.path.join(output, 'SHA256SUMS'), 'w', encoding='utf-8') as f:
            for row in rows:
                if not row['error']:
                    f.write(f'{row["sha256"]}  {row["file"]}\n')

        n_failed = sum(1 for row in rows if row['error'])
        EventLogEntry.objects.create(
            project=project,
            description='Donations exported.',
            message=(
                f'{len(rows) - n_failed} of {len(rows)} donations were exported '
                'with the management command export_donations.'
            )
        )
        if n_failed:
            raise CommandError(
                f'{n_failed} of {len(rows)} donations could not be exported '
                '(see the column "error" in donations.csv).')
        self.stdout.write(self.style.SUCCESS(
            f'Exported {len(rows)} donations to "{output}".'))

    @sensitive_variables()
    def get_decryptor(self, project):
        """
        Returns the decryptor for the project. For super secret projects, the
        project secret is asked for and verified.
        """
        if project.super_secret:
            secret = getpass.getpass('Project secret: ')
        else:
            secret = project.secret_key
        decryptor = Decryption(secret, project.get_salt())

        test_string = 'Teststring'
        encrypted = Encryption(public=project.public_key).encrypt(test_string)
        try:
            correct = decryptor.decrypt(encrypted) == test_string
        except ValueError:
            correct = False
        if not correct:
            raise CommandError('The project secret is incorrect.')
        return decryptor

    @staticmethod
    def export_donation(donation, decryptor, output):
        """
        Writes the donated data of a donation to its own file and returns the
        row describing it in donations.csv. The file is written under a
        temporary name and only renamed once the data has passed the
        integrity check; otherwise it is removed.
        """
        blueprint = donation.blueprint
        relative_path = '/'.join([
            'data',
            donation.participant.external_id,
            f'donation_{donation.pk}_blueprint_{donation.blueprint_id}.json'
        ])
        path = os.path.join(output, *relative_path.split('/'))
        partial_path = path + '.partial'
        os.makedirs(os.path.dirname(path), exist_ok=True)

        row = {
            'donation_id': donation.pk,
            'participant': donation.participant.external_id,
            'blueprint_id': donation.blueprint_id,
            'blueprint_name': blueprint.name if blueprint else None,
            'time_submitted': donation.time_submitted.isoformat(),
            'status': donation.status,
            'consent': donation.consent,
            'file': None,
            'size_bytes': None,
            'sha256': None,
            'utf8_repaired': None,
            'error': None,
        }

        checksum = hashlib.sha256()
        size = 0
        repairer = Utf8Repairer()
        try:
            with open(partial_path, 'wb') as f:
                for chunk in iter_donation_data(donation, decryptor, repairer):
                    f.write(chunk)
                    checksum.update(chunk)
                    size += len(chunk)
        except ValueError as e:
            os.remove(partial_path)
            row['error'] = f'Decryption or integrity check failed: {e}'
            return row

        os.replace(partial_path, path)
        row.update({
            'file': relative_path,
            'size_bytes': size,
            'sha256': checksum.hexdigest(),
            'utf8_repaired': repairer.repaired,
        })
        return row
