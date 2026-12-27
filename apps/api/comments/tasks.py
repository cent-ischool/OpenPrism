from celery import shared_task

from . import notify


@shared_task(name='comments.tasks.send_digests')
def send_digests():
    return notify.send_digests()
