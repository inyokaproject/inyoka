"""
inyoka.planet.models
~~~~~~~~~~~~~~~~~~~~

Database models for the planet.

:copyright: (c) 2007-2026 by the Inyoka Team, see AUTHORS for more details.
:license: BSD, see LICENSE for more details.
"""
import datetime

from django.db import models
from django.db.models import Window
from django.db.models.functions import Lag, Lead
from django.utils import timezone as dj_timezone
from django.utils.translation import gettext_lazy

from inyoka.portal.user import User
from inyoka.utils.clamav import validate_file_infection
from inyoka.utils.forms import FILE_SIZE_HELPTEXT, validate_file_extension
from inyoka.utils.urls import href


class EntryManager(models.Manager):
    def get_latest_entries(self, count=10):
        entries = Entry.objects.filter(hidden=False)
        return entries[:count]

    def filtered_entries(self, user):
        entries = self.get_queryset()

        if not user.has_perm('planet.hide_entry'):
            entries = entries.filter(hidden=False)
            entries = entries.filter(blog__active=True)

            MAX_YEARS_TO_DISPLAY: int = 5
            minimum_date = dj_timezone.now() - datetime.timedelta(
                days=MAX_YEARS_TO_DISPLAY * 365)
            entries = entries.filter(pub_date__gte=minimum_date)

        entries = entries.annotate(
            previous_id=Window(
                expression=Lead("id"),
                order_by='-pub_date',
            ),
            next_id=Window(
                expression=Lag("id"),
                order_by='-pub_date',
            ),
        )

        entries = entries.select_related('blog')

        return entries


class Blog(models.Model):
    name = models.CharField(gettext_lazy('Name of the blog'), max_length=40)
    description = models.TextField(gettext_lazy('Description'), blank=True, null=True)
    blog_url = models.URLField(gettext_lazy('URL of the blog'))
    feed_url = models.URLField(gettext_lazy('URL of the feed'))
    user = models.ForeignKey(
        User,
        verbose_name=gettext_lazy('User'),
        blank=True,
        null=True,
        on_delete=models.PROTECT,
    )
    icon = models.ImageField(gettext_lazy('Icon'), upload_to='planet/icons',
                             blank=True, validators=[validate_file_infection, validate_file_extension],
                             help_text=FILE_SIZE_HELPTEXT)
    last_sync = models.DateTimeField(blank=True, null=True)
    active = models.BooleanField(gettext_lazy('Index the blog'), default=True)

    @property
    def icon_url(self):
        if self.icon:
            return self.icon.url
        return None

    def delete(self):
        self.icon.delete(save=False)
        super().delete()

    def __str__(self):
        return self.name

    def get_absolute_url(self, action='show'):
        if action == 'show':
            return self.blog_url
        else:
            return href(
                *{
                    'edit': ('planet', 'blog', self.id, 'edit'),
                    'delete': ('planet', 'blog', self.id, 'delete'),
                }[action]
            )

    class Meta:
        ordering = ('name',)
        verbose_name = 'Blog'
        verbose_name_plural = 'Blogs'
        permissions = (
            ('suggest_blog', 'Can suggest Blogs'),
        )


class Entry(models.Model):
    objects = EntryManager()
    blog = models.ForeignKey(Blog, on_delete=models.CASCADE)
    guid = models.CharField(max_length=200, unique=True, db_index=True)
    title = models.CharField(max_length=140)
    url = models.URLField()
    text = models.TextField()
    pub_date = models.DateTimeField(db_index=True)
    updated = models.DateTimeField(db_index=True)
    author = models.CharField(max_length=50)
    author_homepage = models.URLField(blank=True, null=True)
    hidden = models.BooleanField(default=False)
    hidden_by = models.ForeignKey(
        User,
        blank=True,
        null=True,
        related_name='hidden_planet_posts',
        on_delete=models.CASCADE,
    )

    def __str__(self):
        return '%s / %s' % (self.blog, self.title)

    def get_absolute_url(self, action='show'):
        if action == 'show':
            return self.url
        else:
            return href(
                *{
                    'hide': ('planet', 'hide', self.id),
                }[action]
            )

    class Meta:
        verbose_name = gettext_lazy('Entry')
        verbose_name_plural = gettext_lazy('Entries')
        get_latest_by = 'pub_date'
        ordering = ('-pub_date',)
        permissions = (
            ('hide_entry', 'Can hide Entry'),
        )
