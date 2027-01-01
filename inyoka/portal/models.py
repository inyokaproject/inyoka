"""
inyoka.portal.models
~~~~~~~~~~~~~~~~~~~~

Models for the portal.

:copyright: (c) 2007-2027 by the Inyoka Team, see AUTHORS for more details.
:license: BSD, see LICENSE for more details.
"""
import csv
import glob
import gzip
import hashlib
import io
import os
import zipfile
from datetime import timedelta
from zipfile import BadZipFile

import requests
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType, ContentTypeManager
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models import Count
from django.db.models.functions import Upper
from django.utils import timezone as dj_timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy
from requests import RequestException

from inyoka.utils.clamav import validate_file_infection
from inyoka.utils.database import InyokaMarkupField
from inyoka.utils.forms import (
    FILE_SIZE_HELPTEXT,
    validate_file_extension,
)
from inyoka.utils.logger import logger
from inyoka.utils.urls import href
from inyoka.wiki.acl import has_privilege as have_wiki_privilege

from .user import User


class SubscriptionManager(ContentTypeManager):
    """
    Manager class for the `Subscription` model.
    """

    def _get_filter(self, user, object, ctype_query):
        if ctype_query is not None:
            ctype = ContentType.objects.get_by_natural_key(*ctype_query)
        else:
            ctype = ContentType.objects.get_for_model(object)
        filter = {'content_type': ctype, 'user': user}

        if object:
            filter['object_id'] = object.id

        return filter

    def user_subscribed(self, user, object, ctype_query=None, clear_notified=False):
        """Return `True` or `False` whether the user has subscribed or not"""
        if user.is_anonymous:
            return False
        filter = self._get_filter(user, object, ctype_query)

        notifies = Subscription.objects.filter(**filter)\
                                       .values_list('notified', flat=True)[:1]
        notified = bool(notifies and notifies[0])
        if clear_notified and notified:
            Subscription.objects.filter(**filter).update(notified=False)
        return bool(notifies)

    def get_for_user(self, user, object, ctype_query=None):
        filter = self._get_filter(user, object, ctype_query)
        return Subscription.objects.get(**filter)

    @classmethod
    def delete_list(cls, user_id, ids):
        if not ids:
            return
        ids = [int(id) for id in ids]
        Subscription.objects.filter(id__in=ids, user__id=int(user_id)).delete()

    @classmethod
    def mark_read_list(cls, user_id, ids):
        if not ids:
            return
        ids = [int(id) for id in ids]
        Subscription.objects.filter(id__in=ids, user__id=int(user_id))\
                            .update(notified=0)


PRIVMSG_FOLDERS_DATA = (
    (0, 'sent', gettext_lazy('Sent')),
    (1, 'inbox', gettext_lazy('Inbox')),
    (2, 'trash', gettext_lazy('Trash')),
    (3, 'archive', gettext_lazy('Archive')))


PRIVMSG_FOLDERS = {}
for folder in PRIVMSG_FOLDERS_DATA:
    PRIVMSG_FOLDERS[folder[0]] = PRIVMSG_FOLDERS[folder[1]] = folder


class PrivateMessageManager(models.Manager):

    def orphan_messages(self):
        q = self.get_queryset()
        q = q.order_by('id').annotate(number_of_entries=Count('privatemessageentry')).filter(number_of_entries=0)
        return q


class PrivateMessage(models.Model):
    """
    Private messages allow users to communicate with each other privately.
    This model represent one of these messages.
    """
    author = models.ForeignKey(User, on_delete=models.CASCADE)
    subject = models.CharField(gettext_lazy('Title'), max_length=255)
    pub_date = models.DateTimeField(gettext_lazy('Date'))
    text = InyokaMarkupField(verbose_name=gettext_lazy('Text'), application='portal')

    objects = PrivateMessageManager()

    class Meta:
        ordering = ('-pub_date',)
        permissions = (
            ('send_group_privatemessage', 'Can send Group Private Messages'),
        )

    def send(self, recipients):
        self.save()
        PrivateMessageEntry(message=self, user=self.author, read=True,
                            folder=PRIVMSG_FOLDERS['sent'][0]).save()
        for recipient in recipients:
            cache.delete(f'portal/pm_count/{recipient.id}')
            PrivateMessageEntry(message=self, user=recipient, read=False,
                                folder=PRIVMSG_FOLDERS['inbox'][0]).save()

    @property
    def recipients(self):
        if not hasattr(self, '_recipients'):
            entries = PrivateMessageEntry.objects.filter(message=self) \
                .exclude(user=self.author).select_related('user')
            self._recipients = [e.user for e in entries]
        return self._recipients

    @property
    def author_avatar(self):
        return self.author.get_profile()

    def get_absolute_url(self, action='show'):
        if action == 'show':
            return href('portal', 'privmsg', self.id)
        elif action == 'reply':
            return href('portal', 'privmsg', 'new', reply_to=self.id)
        elif action == 'reply_to_all':
            return href('portal', 'privmsg', 'new', reply_to_all=self.id)
        elif action == 'forward':
            return href('portal', 'privmsg', 'new', forward=self.id)


class PrivateMessageEntry(models.Model):
    """
    A personal entry for each person who is affected by the private
    message.  This entry can be moved between folders and stores the
    read status flag.
    """
    message = models.ForeignKey('PrivateMessage', on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    read = models.BooleanField(gettext_lazy('Read'), default=False)
    folder = models.SmallIntegerField(gettext_lazy('Folder'),
        null=True,
        choices=[(f[0], f[1]) for f in PRIVMSG_FOLDERS_DATA])

    @property
    def folder_name(self):
        return PRIVMSG_FOLDERS[self.folder][2]

    @property
    def is_own_message(self):
        return self.user.id == self.message.author.id

    @property
    def in_archive(self):
        return self.folder == PRIVMSG_FOLDERS['archive'][0]

    def get_absolute_url(self, action='view'):
        if action == 'view':
            return href('portal', 'privmsg', PRIVMSG_FOLDERS[self.folder][1],
                        self.id)
        elif action == 'reply':
            return href('portal', 'privmsg', 'new', reply_to=self.message_id)
        elif action == 'reply_to_all':
            return href('portal', 'privmsg', 'new', reply_to_all=self.message_id)
        elif action == 'forward':
            return href('portal', 'privmsg', 'new', forward=self.message_id)

    @classmethod
    @transaction.atomic
    def delete_list(cls, user_id, ids):
        if not ids:
            return

        messages = PrivateMessageEntry.objects.only('id', 'read', 'folder') \
                                      .filter(id__in=ids, user__id=user_id)

        trash = PRIVMSG_FOLDERS['trash'][0]
        for message in messages:
            message.folder = None if message.folder == trash else trash
            message.read = True if message.folder == trash else message.read
            message.save()

    @classmethod
    @transaction.atomic
    def clean_private_message_folders(cls):
        """
        Remove all messages in private message folders (except 'archive')
        after end of cache duration according to settings
        has been reached.
        """
        sent = PRIVMSG_FOLDERS['sent'][0]
        inbox = PRIVMSG_FOLDERS['inbox'][0]
        trash = PRIVMSG_FOLDERS['trash'][0]

        privmsgs_trash = PrivateMessageEntry.objects.filter(
            folder=trash,
            message__pub_date__lte=dj_timezone.now() - timedelta(
                days=settings.PRIVATE_MESSAGE_TRASH_DURATION),
            ).exclude(user__groups__name__exact=settings.INYOKA_TEAM_GROUP_NAME)

        privmsgs_inbox_sent = PrivateMessageEntry.objects.filter(
            folder__in=[inbox, sent],
            message__pub_date__lte=dj_timezone.now() - timedelta(
                days=settings.PRIVATE_MESSAGE_INBOX_SENT_DURATION),
            ).exclude(user__groups__name__exact=settings.INYOKA_TEAM_GROUP_NAME)

        privmsgs_trash.delete()
        privmsgs_inbox_sent.delete()

        PrivateMessage.objects.orphan_messages().delete()

    def delete(self):
        if self.folder == PRIVMSG_FOLDERS['trash'][0]:
            self.folder = None
        else:
            self.folder = PRIVMSG_FOLDERS['trash'][0]
        self.save()
        return True

    def archive(self):
        if self.folder != PRIVMSG_FOLDERS['archive'][0]:
            self.folder = PRIVMSG_FOLDERS['archive'][0]
            self.save()
            return True
        return False

    def restore(self):
        if self.folder != PRIVMSG_FOLDERS['trash'][0]:
            return False
        f = self.user == self.message.author and 'sent' or 'inbox'
        self.folder = PRIVMSG_FOLDERS[f][0]
        self.save()
        return True

    class Meta:
        order_with_respect_to = 'message'


class StaticPage(models.Model):
    """
    Stores static pages (imprint, license, etc.)
    """
    key = models.SlugField(gettext_lazy('Key'),
        max_length=25, primary_key=True,
        unique=True, db_index=True,
        help_text=gettext_lazy('Will be used to generate the URL. '
                                'Cannot be changed later.'))
    title = models.CharField(gettext_lazy('Title'), max_length=200)
    content = InyokaMarkupField(
        verbose_name=gettext_lazy('Content'),
        help_text=gettext_lazy('Inyoka syntax required.'),
        application='portal',
    )

    class Meta:
        verbose_name = gettext_lazy('Static page')
        verbose_name_plural = gettext_lazy('Static pages')

    def __repr__(self):
        return '<%s:%s "%s">' % (
            self.__class__.__name__,
            self.key,
            self.title,
        )

    def __str__(self):
        return self.title

    def get_absolute_url(self, action='show'):
        return href(*{
            'show': ('portal', self.key),
            'edit': ('portal', self.key, 'edit'),
            'delete': ('portal', self.key, 'delete'),
        }[action])


class StaticFile(models.Model):
    identifier = models.CharField(gettext_lazy('Identifier'),
        max_length=100, unique=True, db_index=True)
    file = models.FileField(gettext_lazy('File'), upload_to='portal/files',
                            validators=[validate_file_infection, validate_file_extension],
                            help_text=FILE_SIZE_HELPTEXT)
    is_ikhaya_icon = models.BooleanField(
        gettext_lazy('Is Ikhaya icon'),
        default=False,
        help_text=gettext_lazy('Choose this if the file should appear '
                                'as a article or category icon possibility'))

    class Meta:
        verbose_name = gettext_lazy('Static file')
        verbose_name_plural = gettext_lazy('Static files')

    def __str__(self):
        return self.identifier

    def delete(self):
        self.file.delete(save=False)
        super().delete()

    def get_absolute_url(self, action='show'):
        if action == 'show':
            return self.file.url
        return href(*{
            'edit': ('portal', 'files', self.identifier, 'edit'),
            'delete': ('portal', 'files', self.identifier, 'delete')
        }[action])


class Subscription(models.Model):
    objects = SubscriptionManager()

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    notified = models.BooleanField(
        gettext_lazy('User was already notified'),
        default=False)
    ubuntu_version = models.CharField(max_length=5, null=True)

    content_type = models.ForeignKey(ContentType, null=True, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField(null=True, db_index=True)
    content_object = GenericForeignKey('content_type', 'object_id')

    @cached_property
    def is_accessible_for_user(self):
        if self.content_type is None:
            return False

        user = self.user
        model = self.content_type.model

        if model == 'topic':
            return user.has_perm('forum.view_forum', self.content_object.forum)
        if model == 'forum':
            return user.has_perm('forum.view_forum', self.content_object)
        if model == 'page':
            return have_wiki_privilege(user, self.content_object.name, 'read')
        if model == 'user':
            return user.has_perm('portal.subscribe_user')
        if model == 'suggestion':
            return user.has_perm('ikhaya.change_event')
        else:
            # inyoka article subscription
            return True

    def can_read(self, forum_id=None):
        if self.content_type is None and forum_id is not None:
            # Check for ubuntu version subscriptions
            from inyoka.forum.models import Forum

            forum = Forum.objects.get(id=forum_id)

            has_perm = self.user.has_perm('forum.view_forum', forum)
            return has_perm

        return self.is_accessible_for_user

    @classmethod
    def create_auto_subscription(cls, user, topic):
        """
        Subscribes a user to the topic if the user has autosubscription enabled.
        Has no effect, if the user has the 'autosubscribe' setting off or is
        subscribed already.

        Parameters
        ----------
        user : User
            The user to subscribe.
        topic : Topic
            The topic to subscribe the user to.

        Returns
        -------
        None.
        """
        subscribed = cls.objects.user_subscribed(user, topic)
        if user.settings.get('autosubscribe', True) and not subscribed:
             cls.objects.create(user=user, content_object=topic)


class LinkmapManager(models.Manager):

    def flush_cache(self):
        """
        Removes all cache entries for the Linkmap model.
        This should be called, if entries of Linkmap were edited.
        """
        cache.delete_many((Linkmap.CACHE_KEY_MAP, Linkmap.CACHE_KEY_CSS))

    def get_linkmap(self):
        """
        Return a token-to-url-mapping as dictionary for our interwiki links.
        """

        def callback():
            return dict(self.get_queryset().values_list('token', 'url'))

        return cache.get_or_set(Linkmap.CACHE_KEY_MAP, callback, timeout=None)

    def get_css_basename(self):
        """
        Returns the current basename (which includes a changing hash) of the
        current linkmap css. It will also trigger the creation of the css on
        startup or after a change to the linkmap (as the cache key should be
        deleted).

        This method is mainly intended the be used for the template context.
        """
        return cache.get_or_set(Linkmap.CACHE_KEY_CSS, self.generate_css, timeout=None)

    def generate_css(self):
        """
        Generates for each token with icon in Linkmap a piece of css. Latter will
        display the icon near an interwiki link.

        The css is saved at `settings.INYOKA_INTERWIKI_CSS_PATH`. Furthermore, a
        gzip-compressed version with the same content will be saved at the same
        place with a '.gz' postfix.

        A md5-hashsum is used to ensure that browser caches are flushed, if the
        content of the file changed.

        Returns the basename of the current css file.
        """
        css = '/* linkmap for inter wiki links \n :license: BSD*/'
        css += 'a.interwiki { padding-left: 20px; }'

        token_with_icons = self.get_queryset().exclude(icon='').only('token', 'icon')
        for token in token_with_icons:
            css += f'a.interwiki-{token.token} {{ background-image: url("{token.icon.url}"); }}'

        md5_css = hashlib.md5(css.encode()).hexdigest()
        path = settings.INYOKA_INTERWIKI_CSS_PATH.format(hash=md5_css)

        existing_files = glob.glob(settings.INYOKA_INTERWIKI_CSS_PATH.format(hash='*'))
        if path in existing_files:
            return os.path.basename(path)

        directory = os.path.dirname(path)
        if not os.path.exists(directory):
            os.makedirs(directory)

        with open(path, 'w') as f, gzip.open(path + '.gz', 'wt') as compressed:
            f.write(css)
            compressed.write(css)

        for f in existing_files:
            os.remove(f)
            os.remove(f + '.gz')

        return os.path.basename(path)


class Linkmap(models.Model):
    """
    Provides a mapping for the interwikilinks from token to urls.
    """
    CACHE_KEY_MAP = 'portal:linkmap'
    CACHE_KEY_CSS = 'portal:linkmap:css-filname'

    token_validator = RegexValidator(regex=r'^[a-z\-_]+[1-9]*$',
                                     message=gettext_lazy('Only lowercase letters, - and _ allowed. Numbers as postfix.'))

    token = models.CharField(gettext_lazy('Token'), max_length=128, unique=True,
                             validators=[token_validator])
    url = models.URLField(gettext_lazy('Link'))
    icon = models.ImageField(gettext_lazy('Icon'), upload_to='linkmap/icons', blank=True,
                             validators=[validate_file_infection, validate_file_extension])

    objects = LinkmapManager()


class SpamEmailAddressManager(models.Manager):
    def update_spam_emails(self, days: int = 1) -> None:
        """
        Download the stopforumspam email zip and import entries into SpamEmailAddress.
        """

        stopforum_zip_url = (
            f'https://www.stopforumspam.com/downloads/listed_email_{days}_all.zip'
        )

        logger.info('Starting update_spam_email_list')
        try:
            zip_response = requests.get(stopforum_zip_url, timeout=60)
            zip_response.raise_for_status()
        except RequestException as e:
            logger.error(f'Failed to download spam list: {e}')
            return

        def _insert_in_db_if_new(email: str) -> None:
            if self.get_queryset().filter(email__iexact=email).exists():
                logger.debug(f'{email} already in database')
                return

            a = SpamEmailAddress(email=email)
            try:
                a.full_clean()
            except ValidationError as e:
                logger.debug(f'{email}: {e}')
                return

            a.save()
            logger.debug(f'Inserted {email}')

        file_name = f'listed_email_{days}_all.txt'
        try:
            with (
                zipfile.ZipFile(io.BytesIO(zip_response.content)) as z,
                z.open(file_name) as csv_file,
            ):
                reader = csv.reader(l.decode() for l in csv_file)

                for row in reader:
                    email = row[0].strip().lower()
                    _insert_in_db_if_new(email)
        except BadZipFile:
            logger.error(f'Received bad zip file from {stopforum_zip_url}')
            return

        logger.info('Finished update_spam_email_list')

    def prune_old_entries(self) -> None:
        """
        Removes entries from the database which are already longer than 2 years in the database
        (for simplicity, we assume o year has always 365 days).
        """
        two_years_ago = dj_timezone.now() - timedelta(days=365 * 2)
        deleted_summary = (
            self.get_queryset().filter(inserted_at__lt=two_years_ago).delete()
        )

        logger.info(f'Deleted {deleted_summary}')


class SpamEmailAddress(models.Model):
    """
    Contains known spam email addresses. The manager uses stopforumspam as source.
    """

    email = models.EmailField(
        verbose_name=gettext_lazy('Email address'),
        max_length=254,
        unique=True,
        db_index=True,
    )
    inserted_at = models.DateTimeField(
        verbose_name=gettext_lazy('Inserted at'), auto_now_add=True
    )

    objects = SpamEmailAddressManager()

    class Meta:
        verbose_name = gettext_lazy('Spam email address')
        verbose_name_plural = gettext_lazy('Spam email addresses')

        indexes = [
            models.Index(Upper('email'), name='upper_email_idx'),
        ]

    def __str__(self):
        return self.email


class Storage(models.Model):
    key = models.CharField(max_length=200, db_index=True)
    value = InyokaMarkupField(application='portal')


class TicketReasonManager(models.Manager):

    def get_spam_reason(self, content_type):
        """Return the spam reason for the given content type, or ``None``."""
        return self.filter(
            slug=self.model.SPAM_SLUG, content_type=content_type
        ).first()


class TicketReason(models.Model):
    """
    Stores reasons that are offered when creating a ticket. e.g. Spam, Spelling etc.
    """
    SPAM_SLUG = 'spam'

    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, db_index=True)
    reason = models.CharField(max_length=200)
    slug = models.SlugField(null=True, blank=True)
    system_defined = models.BooleanField(
        default=False,
        help_text='Used for predefined reasons like "spam" that cannot be edited/deleted from the gui.'
    )
    subscribers = models.ManyToManyField(User)

    objects = TicketReasonManager()

    class Meta:
        verbose_name = gettext_lazy('Ticket Reason')
        verbose_name_plural = gettext_lazy('Ticket Reasons')
        constraints = [
            models.UniqueConstraint(
                fields=['content_type', 'slug'],
                condition=models.Q(slug__isnull=False),
                name='unique_ticketreason_slug_per_content_type',
            )
        ]

    def __str__(self):
        return self.reason


class Ticket(models.Model):
    OPEN = 0
    IN_PROGRESS = 1
    CLOSED = 2
    STATE_CHOICES = [
        (OPEN, gettext_lazy('Open')),
        (IN_PROGRESS, gettext_lazy('In Progress')),
        (CLOSED, gettext_lazy('Closed')),
    ]

    CACHE_COUNT_KEY = 'portal/ticket_count'

    content_type = models.ForeignKey(
        ContentType, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+')
    object_id = models.PositiveIntegerField(null=True, db_index=True)
    content_object = GenericForeignKey('content_type', 'object_id')

    reporting_user = models.ForeignKey(
        User, related_name='reported_tickets', on_delete=models.CASCADE)
    reporting_time = models.DateTimeField(db_index=True)
    owning_user = models.ForeignKey(
        User, null=True, blank=True, related_name='owned_tickets',
        on_delete=models.SET_NULL)
    owned_time = models.DateTimeField(null=True, blank=True)
    closed_time = models.DateTimeField(null=True, blank=True)
    state = models.SmallIntegerField(
        choices=STATE_CHOICES, default=OPEN, db_index=True)
    reason = models.ForeignKey(
        TicketReason, null=True, blank=True, on_delete=models.SET_NULL,
        verbose_name=gettext_lazy('Reason'),
    )
    reporter_comment = InyokaMarkupField(
        verbose_name=gettext_lazy('Reporter comment'),
        application='portal', blank=True)
    owner_comment = InyokaMarkupField(
        verbose_name=gettext_lazy('Owner comment'),
        application='portal', null=True, blank=True)

    @property
    def is_closed(self) -> bool:
        return self.state == self.CLOSED

    def can_moderate(self, user) -> bool:
        from inyoka.forum.models import Post, Topic

        obj = self.content_object
        if isinstance(obj, Post):
            forum = obj.topic.forum
        elif isinstance(obj, Topic):
            forum = obj.forum
        elif self.content_type and 'forum' == self.content_type.app_label:
            # fall back to global permission in case f.e. all posts of a topic
            # were attached to an existing thread
            return user.has_perm('forum.manage_tickets_forum')
        else:
            return False

        return user.has_perm('forum.moderate_forum', forum)
