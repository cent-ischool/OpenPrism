"""The backup store: an S3 bucket that must not be the app's own (`BACKUP_S3_*`). Layout, under BACKUP_S3_PREFIX:

    runs/<name>/db.dump         pg_dump, custom format
    runs/<name>/manifest.json   written last: a run without it is unfinished and is never offered for a restore
    objects/<hash>              the app's stored files, each content once, shared by every run that needs it
"""
import hashlib
import json
import re

from botocore.exceptions import ClientError
from boto3.s3.transfer import TransferConfig
from django.conf import settings

from projects import storage

NAME = re.compile(r'^\d{8}T\d{6}Z$')
TRANSFER = TransferConfig(max_concurrency=2, multipart_chunksize=16 * 1024 * 1024)  # bounds the memory of a stream


class BackupError(Exception):
    """The message is shown to the operator and stored on the run: never put a credential in it."""


def configured():
    return bool(settings.BACKUP_S3_ENDPOINT_URL and settings.BACKUP_S3_BUCKET)


class Store:
    def __init__(self):
        if not configured():
            raise BackupError('No backup store: set BACKUP_S3_ENDPOINT_URL, BACKUP_S3_BUCKET and its key pair.')
        if (settings.BACKUP_S3_ENDPOINT_URL.rstrip('/'), settings.BACKUP_S3_BUCKET) == (settings.S3_ENDPOINT_URL.rstrip('/'), settings.S3_BUCKET):
            raise BackupError("The backup store is the app's own bucket: losing it would lose the backups too.")
        self.client = storage.make_client(settings.BACKUP_S3_ENDPOINT_URL, settings.BACKUP_S3_REGION,
                                          settings.BACKUP_S3_ACCESS_KEY_ID, settings.BACKUP_S3_SECRET_ACCESS_KEY)
        self.bucket = settings.BACKUP_S3_BUCKET
        prefix = settings.BACKUP_S3_PREFIX.strip('/')
        self.prefix = prefix + '/' if prefix else ''

    def key(self, *parts):
        return self.prefix + '/'.join(parts)

    def list(self, *parts):
        """{key without the store's prefix: size} below a folder."""
        found = {}
        for page in self.client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket, Prefix=self.key(*parts)):
            for obj in page.get('Contents', []):
                found[obj['Key'][len(self.prefix):]] = obj['Size']
        return found

    def upload(self, stream, *parts):
        self.client.upload_fileobj(stream, self.bucket, self.key(*parts), Config=TRANSFER)

    def open(self, *parts):
        return self.client.get_object(Bucket=self.bucket, Key=self.key(*parts))['Body']

    def delete(self, names):
        names = sorted(names)
        for i in range(0, len(names), 1000):
            res = self.client.delete_objects(Bucket=self.bucket, Delete={
                'Objects': [{'Key': self.prefix + n} for n in names[i:i + 1000]], 'Quiet': True})
            if res.get('Errors'):
                raise BackupError(f"Could not delete old backups: {res['Errors'][0].get('Code')}")

    def runs(self):
        """Names of the finished runs, oldest first."""
        return sorted(k.split('/')[1] for k in self.list('runs/') if k.endswith('/manifest.json'))

    def manifest(self, name):
        if not NAME.match(name or ''):
            raise BackupError(f'{name!r} is not the name of a backup (like 20261226T073000Z).')
        try:
            return json.loads(self.open('runs', name, 'manifest.json').read())
        except ClientError as exc:
            if exc.response['Error']['Code'] in ('NoSuchKey', '404'):
                raise BackupError(f'There is no finished backup {name}.') from None
            raise


class Hashing:
    """A readable stream that counts and hashes what passes through."""

    def __init__(self, raw):
        self.raw, self.sha, self.size = raw, hashlib.sha256(), 0

    def read(self, n=-1):
        data = self.raw.read(n)
        self.sha.update(data)
        self.size += len(data)
        return data


def app_objects():
    """{key: {'size', 'etag'}} of everything in the app's bucket."""
    found = {}
    for page in storage.get_client().get_paginator('list_objects_v2').paginate(Bucket=settings.S3_BUCKET):
        for obj in page.get('Contents', []):
            found[obj['Key']] = {'size': obj['Size'], 'etag': obj['ETag'].strip('"')}
    return found
