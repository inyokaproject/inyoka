"""
tests.apps.forum.test_views
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Test forum views.

:copyright: (c) 2012-2027 by the Inyoka Team, see AUTHORS for more details.
:license: BSD, see LICENSE for more details.
"""

import shutil
from datetime import timedelta
from os import makedirs, path
from random import randint
from unittest.mock import Mock, patch

import feedparser
import responses
from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.http import Http404
from django.test import RequestFactory
from django.test.utils import override_settings
from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from freezegun import freeze_time
from guardian.shortcuts import assign_perm, remove_perm

from inyoka.forum import constants, views
from inyoka.forum.constants import (
    TOPICS_PER_PAGE,
    get_distro_choices,
    get_version_choices,
)
from inyoka.forum.models import (
    Attachment,
    Forum,
    Poll,
    PollOption,
    PollVote,
    Post,
    PostRevision,
    Topic,
    mark_all_forums_read,
)
from inyoka.portal.models import Subscription, Ticket, TicketReason
from inyoka.portal.user import User
from inyoka.portal.utils import UbuntuVersion
from inyoka.utils.storage import storage
from inyoka.utils.test import AntiSpamTestCaseMixin, InyokaClient, TestCase
from inyoka.utils.urls import href, url_for
from inyoka.wiki.models import Page


class ForumViewTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.register_user(
            'admin', 'admin@example.test', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()

        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )

        self.category = Forum.objects.create(name='Category')
        self.forum = Forum.objects.create(name='Forum', parent=self.category)
        self.other_forum = Forum.objects.create(
            name='Other forum', parent=self.category
        )

        self.topic = Topic.objects.create(
            title='Test topic', author=self.admin, forum=self.forum
        )
        self.post = Post.objects.create(
            text='First post', author=self.admin, topic=self.topic, position=0
        )
        self.second_post = Post.objects.create(
            text='Second post', author=self.admin, topic=self.topic, position=1
        )

        self.client.defaults['HTTP_HOST'] = f'forum.{settings.BASE_DOMAIN_NAME}'
        self.client.force_login(self.admin)


class TestViews(AntiSpamTestCaseMixin, TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        self.admin = User.objects.register_user(
            'admin', 'admin@example.com', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()

        self.user = User.objects.register_user(
            'user', 'user@example.com', 'user', False
        )
        self.system_user = User.objects.get_system_user()

        self.forum1 = Forum.objects.create(name='Forum 1')
        self.forum2 = Forum.objects.create(name='Forum 2', parent=self.forum1)
        self.forum3 = Forum.objects.create(name='Forum 3', parent=self.forum1)

        self.topic = Topic.objects.create(
            title='A test Topic', author=self.user, forum=self.forum2
        )
        self.post = Post.objects.create(
            text='Post 1', author=self.user, topic=self.topic, position=0
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.login(username='admin', password='admin')

    def tearDown(self):
        from inyoka.portal import user

        user._ANONYMOUS_USER = None
        user._SYSTEM_USER = None

    def _setup_pagination(self):
        """Create enough topics for pagination test"""
        posts = []

        def newtopic():
            t = Topic.objects.create(
                title='Title %s' % randint(1, 100000),
                author=self.user,
                forum=self.forum3,
            )
            p = Post.objects.create(
                topic=t,
                text='Post %s' % randint(1, 100000),
                author=self.user,
                position=0,
            )
            t.first_post_id = p.id
            t.save()
            for i in range(1, randint(2, 3)):
                posts.append(
                    Post(
                        text='More Posts %s' % randint(1, 100000),
                        topic=t,
                        author=self.user,
                        position=i,
                    )
                )
            for i in range(1, randint(2, 3)):
                posts.append(
                    Post(
                        text='More Posts %s' % randint(1, 100000),
                        topic=t,
                        author=self.admin,
                        position=i,
                    )
                )

        self.num_topics_on_last_page = int(round(constants.TOPICS_PER_PAGE * 0.66))
        for i in range(1, 4 * constants.TOPICS_PER_PAGE + self.num_topics_on_last_page):
            newtopic()
        Post.objects.bulk_create(posts)

    def test_create_ticket_for_post_get(self):
        response = self.client.get('/post/%d/ticket/' % self.post.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['target'], self.post)
        self.assertEqual(response.context['topic'], self.topic)

    def test_create_ticket_for_topic_get(self):
        response = self.client.get('/topic/%s/ticket/' % self.topic.slug)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['target'], self.topic)
        self.assertEqual(response.context['topic'], self.topic)

    def test_create_ticket_reasons_filtered_to_post(self):
        response = self.client.get('/post/%d/ticket/' % self.post.id)
        post_ct = ContentType.objects.get_for_model(Post)
        reasons = response.context['form'].fields['reason'].queryset
        self.assertTrue(reasons.exists())
        self.assertTrue(all(r.content_type_id == post_ct.id for r in reasons))

    def test_create_ticket_reasons_filtered_to_topic(self):
        response = self.client.get('/topic/%s/ticket/' % self.topic.slug)
        topic_ct = ContentType.objects.get_for_model(Topic)
        reasons = response.context['form'].fields['reason'].queryset
        self.assertTrue(reasons.exists())
        self.assertTrue(all(r.content_type_id == topic_ct.id for r in reasons))

    def test_create_ticket_for_post_creates_ticket(self):
        post_ct = ContentType.objects.get_for_model(Post)
        reason = TicketReason.objects.filter(content_type=post_ct).first()
        response = self.client.post(
            '/post/%d/ticket/' % self.post.id,
            {'reason': reason.id, 'reporter_comment': 'spam attempt'},
        )
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(content_type=post_ct, object_id=self.post.id)
        self.assertEqual(ticket.reporting_user, self.admin)
        self.assertEqual(ticket.reason, reason)
        self.assertEqual(ticket.state, Ticket.OPEN)

    def test_create_ticket_for_topic_creates_ticket(self):
        topic_ct = ContentType.objects.get_for_model(Topic)
        reason = TicketReason.objects.filter(content_type=topic_ct).first()
        response = self.client.post(
            '/topic/%s/ticket/' % self.topic.slug,
            {'reason': reason.id, 'reporter_comment': 'wrong forum'},
        )
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(content_type=topic_ct, object_id=self.topic.id)
        self.assertEqual(ticket.reporting_user, self.admin)
        self.assertEqual(ticket.reason, reason)

    def test_create_ticket_invalid_form(self):
        response = self.client.post(
            f'/topic/{self.topic.slug}/ticket/',
            {'reason': 'invalid', 'reporter_comment': 'invalid reason'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Ticket.objects.exists())

    def test_create_ticket__notification_send(self):
        topic_ct = ContentType.objects.get_for_model(Topic)
        reason = TicketReason.objects.filter(content_type=topic_ct).first()
        reason.subscribers.add(self.admin)

        self.client.post(
            '/topic/%s/ticket/' % self.topic.slug,
            {'reason': reason.id, 'reporter_comment': 'wrong forum'},
        )

        self.assertEqual(mail.outbox[0].subject, 'inyokaproject.org: New ticket')

    def test_create_ticket___subscriber_without_permission(self):
        topic_ct = ContentType.objects.get_for_model(Topic)
        reason = TicketReason.objects.filter(content_type=topic_ct).first()
        reason.subscribers.add(self.user)

        self.client.post(
            '/topic/%s/ticket/' % self.topic.slug,
            {'reason': reason.id, 'reporter_comment': 'wrong forum'},
        )

        self.assertCountEqual(reason.subscribers.all(), [])

    def test_create_ticket_unknown_post_404(self):
        response = self.client.get('/post/9999999/ticket/')
        self.assertEqual(response.status_code, 404)

    def test_create_ticket_unknown_topic_404(self):
        response = self.client.get('/topic/does-not-exist/ticket/')
        self.assertEqual(response.status_code, 404)

    def test_create_ticket_anonymous_redirects_to_login(self):
        self.client.logout()
        response = self.client.get('/post/%d/ticket/' % self.post.id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_create_ticket_without_view_perm_denied(self):
        self.client.logout()
        self.client.login(username='user', password='user')
        response = self.client.get('/post/%d/ticket/' % self.post.id)
        self.assertEqual(response.status_code, 403)

    @patch('inyoka.forum.views.send_notification')
    def test_movetopic(self, mock_send):
        self.assertEqual(Topic.objects.get(id=self.topic.id).forum_id, self.forum2.id)
        response = self.client.post(
            '/topic/%s/move/' % self.topic.slug, {'forum': self.forum3.id}
        )
        self.assertEqual(response.status_code, 302)

        self.assertEqual(mock_send.call_count, 1)  # only the topic author
        mock_send.assert_called_with(
            self.user,
            'topic_moved',
            _('Your topic “%(topic)s” was moved.') % {'topic': 'A test Topic'},
            {
                'username': self.user.username,
                'topic': self.topic,
                'mod': self.admin.username,
                'forum_name': 'Forum 3',
                'old_forum_name': 'Forum 2',
            },
        )

        self.assertEqual(Topic.objects.get(id=self.topic.id).forum_id, self.forum3.id)

    def test_movetopic_get_initial(self):
        response = self.client.get(f'/topic/{self.topic.slug}/move/')
        self.assertEqual(response.status_code, 200)

    def test_movetopic_permission(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f'/topic/{self.topic.slug}/move/',
            {'forum': self.forum2.pk, 'edit_post': 'yes'},
        )
        self.assertEqual(response.status_code, 403)

    def test_movetopic_edit_post(self):
        self.client.force_login(self.admin)
        with patch('inyoka.forum.views.send_notification'):
            response = self.client.post(
                f'/topic/{self.topic.slug}/move/',
                {'forum': self.forum3.pk, 'edit_post': 'yes'},
                follow=True,
            )
        self.assertRedirects(response, url_for(self.post, 'edit'))

    def test_movetopic_invalid_form(self):
        topic = Topic.objects.create(
            title='Admin topic', author=self.admin, forum=self.forum2
        )

        response = self.client.post(
            f'/topic/{topic.slug}/move/',
            {'forum': 'invalid'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select a valid choice.')

    @patch('inyoka.forum.views.send_notification')
    @patch('inyoka.forum.views.send_notification_for_topics')
    def test_movetopic_notification(
        self, send_notification_for_topics, send_notification
    ):
        topic = Topic.objects.create(
            title='Admin topic', author=self.admin, forum=self.forum2
        )
        response = self.client.post(
            f'/topic/{topic.slug}/move/',
            {'forum': self.forum3.pk},
        )
        self.assertEqual(response.status_code, 302)

        send_notification.assert_not_called()
        send_notification_for_topics.assert_called_once()

    def test_continue_admin_index(self):
        """The Parameter continue was renamed into next"""
        response = self.client.get('/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_continue_admin_forum(self):
        """The Parameter continue was renamed into next"""
        response = self.client.get('/forum/%s/' % self.forum2.slug, follow=True)
        self.assertEqual(response.status_code, 200)

    def test_continue_admin_topic(self):
        """The Parameter continue was renamed into next"""
        response = self.client.get('/topic/%s/' % self.topic.slug, follow=True)
        self.assertEqual(response.status_code, 200)

    def test_continue_user_index(self):
        """The Parameter continue was renamed into next"""
        self.client.logout()
        self.client.login(username='user', password='user')
        response = self.client.get('/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_continue_user_forum(self):
        """The Parameter continue was renamed into next"""
        self.client.logout()
        self.client.login(username='user', password='user')
        response = self.client.get('/forum/%s/' % self.forum2.slug, follow=True)
        self.assertEqual(response.status_code, 403)

    def test_continue_user_topic(self):
        """The Parameter continue was renamed into next"""
        self.client.logout()
        self.client.login(username='user', password='user')
        response = self.client.get('/topic/%s/' % self.topic.slug, follow=True)
        self.assertEqual(response.status_code, 403)

    @patch('inyoka.forum.views.TOPICS_PER_PAGE', 4)
    @patch('inyoka.forum.constants.TOPICS_PER_PAGE', 4)
    def test_topiclist(self):
        self._setup_pagination()
        self.assertEqual(
            len(self.client.get('/last24/').context['topics']),
            constants.TOPICS_PER_PAGE,
        )
        self.assertEqual(
            len(self.client.get('/last24/3/').context['topics']),
            constants.TOPICS_PER_PAGE,
        )
        self.assertEqual(
            len(self.client.get('/last24/5/').context['topics']),
            self.num_topics_on_last_page,
        )
        self.assertTrue(self.client.get('/last24/6/').status_code == 404)

    def test_topiclist__content(self):
        topic = Topic.objects.create(
            title='very old Topic', author=self.user, forum=self.forum2
        )
        Post.objects.create(
            text='Post 1',
            author=self.user,
            topic=topic,
            position=0,
            pub_date='2002-1-1T11:11Z',
        )

        response = self.client.get('/last24/')

        self.assertContains(response, 'A test Topic')
        self.assertNotContains(response, topic.title)

    def test_service_splittopic(self):
        t1 = Topic.objects.create(
            title='A: topic', slug='a:-topic', author=self.user, forum=self.forum2
        )
        p1 = Post.objects.create(text='Post 1', author=self.user, topic=t1)

        t2 = Topic.objects.create(
            title='Another topic', author=self.user, forum=self.forum2
        )
        p2 = Post.objects.create(text='Post 1', author=self.user, topic=t2)

        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': p1.pk,
                'topic': 'a%3A-topic',
            },
        )
        response = self.client.get('/topic/a%3A-topic/split/')
        self.assertEqual(response.status_code, 200)  # was 302 before

        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': p2.pk,
                'topic': t2.slug,
            },
        )
        response = self.client.get('/topic/%s/split/' % t2.slug)
        self.assertEqual(response.status_code, 200)

    def test_splittopic(self):

        def valuelist(topicid, field='id'):
            if isinstance(field, (list, tuple)):
                return list(
                    Post.objects.filter(topic_id=topicid)
                    .values_list(*field)
                    .order_by('position')
                )
            else:
                return list(
                    Post.objects.filter(topic_id=topicid)
                    .values_list(field, flat=True)
                    .order_by('position')
                )

        t1 = Topic.objects.create(
            title='Topic 1', slug='topic-1', author=self.user, forum=self.forum2
        )
        p11 = Post.objects.create(
            text='Post 1-1', author=self.user, topic=t1, position=0
        )
        p12 = Post.objects.create(text='Post 1-2', author=self.user, topic=t1)
        p13 = Post.objects.create(text='Post 1-3', author=self.user, topic=t1)

        t2 = Topic.objects.create(
            title='Topic 2', slug='topic-2', author=self.user, forum=self.forum2
        )
        p21 = Post.objects.create(
            text='Post 2-1', author=self.user, topic=t2, position=0
        )
        p22 = Post.objects.create(text='Post 2-2', author=self.user, topic=t2)
        p23 = Post.objects.create(text='Post 2-3', author=self.user, topic=t2)

        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': p12.pk,
                'from_here': 'true',
                'topic': t1.slug,
            },
        )
        self.client.post(
            '/topic/%s/split/' % t1.slug, {'action': 'add', 'topic_to_move': t2.slug}
        )

        # The order in Topic 2 should now be
        # p21 p22 p23 p12 p13
        self.assertEqual(Post.objects.filter(topic_id=t1.pk).count(), 1)
        self.assertEqual(Post.objects.filter(topic_id=t2.pk).count(), 5)
        self.assertEqual(valuelist(t1.pk), [p11.pk])
        self.assertEqual(valuelist(t2.pk), [p21.pk, p22.pk, p23.pk, p12.pk, p13.pk])
        self.assertEqual(valuelist(t1.pk, 'position'), [0])
        self.assertEqual(valuelist(t2.pk, 'position'), list(range(0, 5)))

        # We will now strip all posts beginning at p22 from t2
        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': p22.pk,
                'from_here': 'true',
                'topic': t2.slug,
            },
        )
        self.client.post(
            '/topic/%s/split/' % t2.slug, {'action': 'add', 'topic_to_move': t1.slug}
        )
        # The order in Topic 1 should now be
        # p11 p22 p23 p12 p13
        # Previously it was
        # for Topic 1 p11 p22 p23 and for Topic 2 p21 p12 p13
        self.assertEqual(Post.objects.filter(topic_id=t1.pk).count(), 5)
        self.assertEqual(Post.objects.filter(topic_id=t2.pk).count(), 1)
        self.assertEqual(valuelist(t1.pk), [p11.pk, p22.pk, p23.pk, p12.pk, p13.pk])
        self.assertEqual(valuelist(t2.pk), [p21.pk])
        self.assertEqual(valuelist(t1.pk, 'position'), list(range(0, 5)))
        self.assertEqual(valuelist(t2.pk, 'position'), [0])

    def test_splittopic_missing_permission(self):
        self.client.force_login(self.user)

        response = self.client.get(f'/topic/{self.topic.slug}/split/')

        self.assertEqual(response.status_code, 403)

    def test_splittopic_missing_selection(self):
        self.client.force_login(self.admin)

        response = self.client.get(f'/topic/{self.topic.slug}/split/', follow=True)

        self.assertRedirects(response, url_for(self.topic))
        self.assertContains(response, 'No post selected.')

    def test_splittopic_circular_target(self):
        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': self.post.pk,
                'topic': self.topic.slug,
            },
        )

        response = self.client.post(
            f'/topic/{self.topic.slug}/split/',
            {'action': 'add', 'topic_to_move': self.topic.slug},
            follow=True,
        )

        self.assertRedirects(response, '/topic/a-test-topic/split/')
        self.assertContains(response, 'You cannot set this topic as target.')

    def test_splittopic_invalid_form(self):
        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': self.post.pk,
                'topic': self.topic.slug,
            },
        )

        response = self.client.post(
            f'/topic/{self.topic.slug}/split/', {'action': 'invalid'}
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<h2>Split topic')

    def test_splittopic_new_topic_hidden_first_post(self):
        self.post.hidden = True
        self.post.save()

        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': self.post.pk,
                'topic': self.topic.slug,
            },
        )

        response = self.client.post(
            f'/topic/{self.topic.slug}/split/',
            {
                'action': 'new',
                'new_title': 'New topic',
                'forum': self.forum3.pk,
            },
            follow=True,
        )
        self.assertRedirects(response, '/topic/a-test-topic/split/')
        self.assertContains(
            response, 'The First post of the new topic must not be hidden.'
        )

    def test_splittopic_new_topic_and_edit_post(self):
        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': self.post.pk,
                'topic': self.topic.slug,
            },
        )

        response = self.client.post(
            f'/topic/{self.topic.slug}/split/',
            {
                'action': 'new',
                'new_title': 'Split topic',
                'forum': self.forum3.pk,
                'ubuntu_version': '',
                'ubuntu_distro': '',
                'edit_post': 'yes',
            },
        )
        self.assertRedirects(response, url_for(self.post, 'edit'))
        self.post.refresh_from_db()
        self.assertEqual(self.post.topic.forum, self.forum3)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_topic_mark_ham_admin(self):
        topic = Topic.objects.create(
            title='A test Topic',
            author=self.user,
            forum=self.forum2,
            hidden=True,
        )
        post = Post.objects.create(
            text='Post 1', author=self.user, topic=topic, position=0, hidden=False
        )
        self.make_valid_key()
        self.make_mark_ham()

        response = self.client.post('/post/%d/ham/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 302)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertFalse(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_topic_mark_spam_admin(self):
        topic = Topic.objects.create(
            title='A test Topic',
            author=self.user,
            forum=self.forum2,
        )
        post = Post.objects.create(
            text='Post 1',
            author=self.user,
            topic=topic,
            position=0,
        )
        self.make_valid_key()
        self.make_mark_spam()

        response = self.client.post('/post/%d/spam/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 302)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertTrue(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_topic_mark_ham_user(self):
        self.client.logout()
        self.client.login(username='user', password='user')

        topic = Topic.objects.create(
            title='A test Topic',
            author=self.user,
            forum=self.forum2,
            hidden=True,
        )
        post = Post.objects.create(
            text='Post 1', author=self.user, topic=topic, position=0
        )
        self.make_valid_key()
        self.make_mark_ham()

        response = self.client.post('/post/%d/ham/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 403)
        post = Post.objects.get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertTrue(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_topic_mark_spam_user(self):
        self.client.logout()
        self.client.login(username='user', password='user')

        topic = Topic.objects.create(
            title='A test Topic',
            author=self.user,
            forum=self.forum2,
        )
        post = Post.objects.create(
            text='Post 1', author=self.user, topic=topic, position=0
        )
        self.make_valid_key()
        self.make_mark_spam()

        response = self.client.post('/post/%d/spam/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 403)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertFalse(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_post_mark_ham_admin(self):
        post = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1, hidden=True
        )
        self.make_valid_key()
        self.make_mark_ham()
        response = self.client.post('/post/%d/ham/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 302)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertFalse(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_post_mark_spam_admin(self):
        post = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1, hidden=False
        )
        self.make_valid_key()
        self.make_mark_spam()
        response = self.client.post('/post/%d/spam/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 302)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertTrue(post.hidden)
        self.assertFalse(post.topic.hidden)

    def test_mark_ham_spam_unknown_action(self):
        request = RequestFactory().post('/', {'confirm': 'send'})
        request.user = self.admin

        response = views.mark_ham_spam(request, self.post.pk, action='unknown')

        self.assertRedirects(
            response, url_for(self.post), fetch_redirect_response=False
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_post_mark_ham_user(self):
        self.client.logout()
        self.client.login(username='user', password='user')

        post = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1, hidden=True
        )
        self.make_valid_key()
        self.make_mark_ham()
        response = self.client.post('/post/%d/ham/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 403)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertTrue(post.hidden)
        self.assertFalse(post.topic.hidden)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_post_mark_spam_user(self):
        self.client.logout()
        self.client.login(username='user', password='user')

        post = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1, hidden=False
        )
        self.make_valid_key()
        self.make_mark_spam()
        response = self.client.post('/post/%d/spam/' % post.pk, {'confirm': 'send'})
        self.assertEqual(response.status_code, 403)
        post = Post.objects.select_related('topic').get(pk=post.pk)
        self.assertFalse(post.hidden)
        self.assertFalse(post.topic.hidden)


class TestCategoryView(ForumViewTestCase):
    def test_category_index(self):
        response = self.client.get(f'/category/{self.category.slug}/')
        self.assertEqual(response.status_code, 200)

    def test_unknown_category(self):
        response = self.client.get('/category/unknown-category/')
        self.assertEqual(response.status_code, 404)

    def test_category_welcome_redirect(self):
        self.category.welcome_title = 'Welcome'
        self.category.welcome_text = 'Read this'
        self.category.save()

        response = self.client.get(f'/category/{self.category.slug}/')

        self.assertRedirects(
            response,
            url_for(self.category, 'welcome'),
            fetch_redirect_response=False,
        )

    def test_hidden_category_setting_is_returned(self):
        self.admin.settings['hidden_forum_categories'] = [self.category.slug]
        self.admin.save()

        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.category.slug, response.context['hidden_categories'])


class TestForumView(ForumViewTestCase):
    def test_category_is_not_a_forum(self):
        response = self.client.get(f'/forum/{self.category.slug}/')

        self.assertEqual(response.status_code, 404)

    def test_missing_forum(self):
        response = self.client.get('/forum/unknown-forum/')

        self.assertEqual(response.status_code, 404)

    def test_forum_welcome_redirect(self):
        self.forum.welcome_title = 'Welcome'
        self.forum.welcome_text = 'Read this'
        self.forum.save()

        response = self.client.get(f'/forum/{self.forum.slug}/')

        self.assertRedirects(
            response,
            url_for(self.forum, 'welcome'),
            fetch_redirect_response=False,
        )


class TestTopicList(ForumViewTestCase):
    def test_status_code(self):
        responses = [
            (self.client.get('/unanswered/'), 200),
            (self.client.get('/unsolved/'), 200),
            (self.client.get('/egosearch/'), 200),
            (self.client.get(f'/egosearch/{self.admin.username}/'), 404),
            (self.client.get(f'/egosearch/{self.user.username}/'), 404),
            (self.client.get(f'/topic_author/{self.admin.username}/'), 200),
            (self.client.get('/last24/?version=24.04'), 200),
            (self.client.get('/newposts/'), 200),
            (self.client.get(f'/newposts/{self.forum.slug}/'), 200),
            (self.client.get(f'/unanswered/{self.forum.slug}/'), 200),
        ]
        for response, status_code in responses:
            with self.subTest(response=response.request):
                self.assertEqual(response.status_code, status_code)

    def test_pagination_limit(self):
        response = self.client.get('/newposts/51/')
        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)

    def test_limit_hours(self):
        response = self.client.get('/last25/')
        self.assertEqual(response.status_code, 404)

    def test_anonymous_egosearch(self):
        self.client.logout()

        response = self.client.get('/egosearch/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def create_topic(self, title, author, replies=(), solved=False):
        topic = Topic.objects.create(
            title=title, author=author, forum=self.forum, solved=solved
        )
        for position, post_author in enumerate((author, *replies)):
            Post.objects.create(
                text=f'{title} post {position}',
                author=post_author,
                topic=topic,
                position=position,
            )
        return topic

    def test_unanswered_and_unsolved_filters(self):
        unanswered = self.create_topic('Unanswered', self.user)
        answered = self.create_topic('Answered', self.user, replies=(self.admin,))
        self.create_topic('Solved', self.user, replies=(self.admin,), solved=True)

        response = self.client.get('/unanswered/')
        self.assertEqual(
            set(response.context['topics'].values_list('id', flat=True)),
            {unanswered.id},
        )

        response = self.client.get('/unsolved/')
        self.assertEqual(
            set(response.context['topics']),
            {self.topic, unanswered, answered},
        )

    def test_topic_author_filter(self):
        authored = self.create_topic('By user', self.user)
        self.create_topic('By admin', self.admin)

        response = self.client.get('/topic_author/user/')
        self.assertEqual(
            set(response.context['topics'].values_list('id', flat=True)),
            {authored.id},
        )

    def test_involved_topics_include_topics_with_user_replies(self):
        replied_to = self.create_topic('User replied', self.user, replies=(self.admin,))
        self.create_topic('No admin reply', self.user)

        response = self.client.get('/egosearch/')
        self.assertEqual(
            set(response.context['topics']),
            {self.topic, replied_to},
        )

    def test_posts_by_another_user(self):
        self.create_topic('By user', self.user, replies=(self.admin,))
        request = RequestFactory().get('/egosearch/')
        request.user = self.admin

        response = views.topiclist(request, action='author', user=self.user.username)

        self.assertIn(f'Posts by “{self.user.username}”', response.content.decode())

    def test_newposts_excludes_read_topics(self):
        self.user._readstatus.data = {self.forum.id: [None, {self.post.id}]}
        self.user.forum_read_status = self.user._readstatus.serialize()
        self.user.save(update_fields=('forum_read_status',))
        self.client.force_login(self.user)

        response = self.client.get('/newposts/')

        self.assertNotIn(self.topic, response.context['topics'])

    def test_topiclist_excludes_private_forums(self):
        private_forum = Forum.objects.create(name='Private forum')
        private_topic = self.create_topic('Private topic', self.user)
        private_topic.forum = private_forum
        private_topic.save()
        self.client.force_login(self.user)

        response = self.client.get('/newposts/')

        self.assertNotIn(private_topic, response.context['topics'])

    def test_topiclist_filters_by_visible_forum(self):
        response = self.client.get(f'/unanswered/{self.forum.slug}/')

        self.assertEqual(response.context['forum'], self.forum)

    def test_topiclist_other_action_than_newposts(self):
        request = RequestFactory().get('/')
        request.user = self.admin

        response = views.topiclist(request, action='author', user=self.user.username)

        self.assertIn(f'Posts by “{self.user.username}”', response.content.decode())

    def test_topiclist_unknown_action_raises(self):
        request = RequestFactory().get('/')
        request.user = self.admin

        with self.assertRaises(NotImplementedError):
            views.topiclist(request, action='unknown')

    def test_topiclist_filter_hidden_forum(self):
        private_forum = Forum.objects.create(name='Private forum')
        topic = Topic.objects.create(
            title='private title', author=self.admin, forum=private_forum
        )
        Post.objects.create(
            text=f'{topic.title} post 0',
            author=self.admin,
            topic=topic,
            position=0,
        )

        request = RequestFactory().get('/')
        request.user = self.user

        response = views.topiclist(
            request, action='unanswered', forum=private_forum.slug
        )
        self.assertContains(response, 'No topics were found.')


class TestUserPostCounter(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.com', 'user', False
        )
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username='user', password='user')
        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

        self.forum = Forum.objects.create()

    def test_hide_post(self):
        """
        Tests that the user post counter is decreased, when a post is hidden.
        """
        topic = Topic.objects.create(forum=self.forum, author=self.user)
        Post.objects.create(author=self.user, topic=topic)
        post2 = Post.objects.create(author=self.user, topic=topic)
        cache.set(self.user.post_count.cache_key, 2)

        self.client.post(f'/post/{post2.id}/hide/', {'confirm': 'yes'})

        self.assertEqual(self.user.post_count.value(), 1)

    def test_show_post(self):
        """
        Tests that the user post counter is increased, when a post is un hidden.
        """
        topic = Topic.objects.create(forum=self.forum, author=self.user)
        Post.objects.create(author=self.user, topic=topic)
        post2 = Post.objects.create(author=self.user, topic=topic, hidden=True)
        cache.set(self.user.post_count.cache_key, 1)

        self.client.post(f'/post/{post2.id}/restore/', {'confirm': 'yes'})

        self.assertEqual(self.user.post_count.value(), 2)

    def test_delete_hidden_post(self):
        """
        Tests that the post counter is not changed when a hidden post is deleted.
        """
        topic = Topic.objects.create(forum=self.forum, author=self.user)
        Post.objects.create(author=self.user, topic=topic)
        post2 = Post.objects.create(author=self.user, topic=topic, hidden=True)
        cache.set(self.user.post_count.cache_key, 1)

        self.client.post(f'/post/{post2.id}/delete/', {'confirm': 'yes'})

        self.assertEqual(self.user.post_count.value(), 1)


class TestPostEditView(AntiSpamTestCaseMixin, TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        self.admin = User.objects.register_user(
            'admin', 'admin@example.com', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()
        self.user = User.objects.register_user(
            'user', 'user@example.com', 'user', False
        )

        self.category = Forum.objects.create(name='Category')
        self.forum = Forum.objects.create(name='Forum', parent=self.category)

        self.public_category = Forum.objects.create(name='Public category')
        self.public_forum = Forum.objects.create(
            name='Public forum', parent=self.public_category
        )

        for privilege in (
            'forum.view_forum',
            'forum.add_topic_forum',
            'forum.add_reply_forum',
        ):
            assign_perm(privilege, registered_group, self.category)
            assign_perm(privilege, registered_group, self.forum)
            assign_perm(privilege, registered_group, self.public_category)
            assign_perm(privilege, registered_group, self.public_forum)

        assign_perm('forum.view_forum', anonymous_group, self.public_category)
        assign_perm('forum.view_forum', anonymous_group, self.public_forum)

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def tearDown(self):
        from inyoka.portal import user

        self.client.logout()
        for att in Attachment.objects.all():
            att.delete()  # This removes the files too
        PollOption.objects.all().delete()
        Poll.objects.all().delete()

        cache.clear()
        cache.clear()
        user._ANONYMOUS_USER = None

    def post_request(
        self,
        path,
        postdata,
        topics,
        posts,
        attachments=None,
        polls=None,
        polloptions=None,
        submit=False,
        fail_if_post_count_differs=True,
    ):
        """
        fail_if_post_count_differs: If true, an AssertionError is raised, if the resulting topic has more posts than given as parameter post.
            If the topic contains posts of previous submits, you need to set this parameter to False.
        """
        if submit:
            if 'preview' in postdata:
                postdata.pop('preview')
            postdata['send'] = True
        else:
            if 'send' in postdata:
                postdata.pop('send')
            postdata['preview'] = True
        with translation.override('en-us'):
            response = self.client.post(path, postdata)
        self.assertEqual(Topic.objects.count(), topics)
        if fail_if_post_count_differs:
            self.assertEqual(Post.objects.count(), posts)
        if attachments:
            self.assertEqual(Attachment.objects.count(), attachments)
        if polls:
            self.assertEqual(Poll.objects.count(), polls)
        if polloptions:
            self.assertEqual(PollOption.objects.count(), polloptions)
        return response

    def assertAttachmentInHTML(self, attachment, response):
        pattern = '<li><a href="%(url)s">%(name)s</a> - %(size)d Bytes<button type="submit" name="delete_attachment" value="%(pk)d">Delete</button></li>'
        self.assertInHTML(
            pattern
            % {
                'size': attachment.size,
                'url': attachment.get_absolute_url(),
                'name': attachment.name,
                'pk': attachment.pk,
            },
            response.content.decode(),
            count=1,
        )

    def assertPreviewInHTML(self, text, response):
        pattern = '<div class="preview_wrapper"><h2 class="title">Preview</h2><div class="preview"><p>%s</p></div></div>'
        content = response.content.decode()
        self.assertInHTML(pattern % text, content, count=1)

    def test_newtopic(self):
        self.client.login(username='admin', password='admin')
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 1, 1, submit=True
        )

        # Check that the content is in the database
        self.assertEqual(
            Topic.objects.get(slug='newpost-title').last_post.text,
            'newpost text',
        )

    def test_newtopic__text_whitespace_not_stripped(self):
        self.client.login(username='admin', password='admin')

        text = ' * a \n * b\n'
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': text,
        }

        # Test send
        self.post_request(
            f'/forum/{self.forum.slug}/newtopic/', postdata, 1, 1, submit=True
        )

        # Check that the content is in the database
        self.assertEqual(
            Topic.objects.get(slug='newpost-title').last_post.text,
            text,
        )

    def test_newtopic_user(self):
        self.client.login(username='user', password='user')
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 1, 1, submit=True
        )

        # Check that the content is in the Database
        self.assertEqual(
            Topic.objects.get(slug='newpost-title').last_post.text,
            'newpost text',
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_newtopic_user_spam(self):
        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.public_forum.slug, postdata, 0, 0
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.public_forum.slug, postdata, 1, 1, submit=True
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        content = response.content.decode()

        self.assertInHTML(
            '<div class="message info">Your submission needs approval '
            'by a team member and is hidden meanwhile. Please be patient, '
            'we will get to it as soon as possible.</div>',
            content,
            count=1,
        )
        self.assertInHTML(
            '<div class="message info">This topic is hidden. Either it '
            'needs to be activated by moderators or it has been hidden '
            'explicitly by moderators.</div>',
            content,
            count=1,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_newtopic_user_spam_with_other_authors_post(self):
        """
        A hidden topic is visible to the author if all posts of that topic belong to the same user.
        This check adds a post by another user (admin) and the original poster should not be able to view it.
        See https://github.com/inyokaproject/inyoka/pull/1191
        """
        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        # Post it
        self.post_request(
            '/forum/%s/newtopic/' % self.public_forum.slug, postdata, 1, 1, submit=True
        )

        self.client.logout()
        self.client.login(username='admin', password='admin')
        self.post_request(
            '/topic/newpost-title/reply/',
            postdata,
            1,
            1,
            submit=True,
            fail_if_post_count_differs=False,
        )
        self.client.logout()
        self.client.login(username='user', password='user')

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        self.assertContains(
            response,
            'You do not have permissions to access this page.',
            count=1,
            status_code=403,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_newtopic_frequent_user_spam(self):
        # frequent users (>100 posts) should be excluded from spam detection
        cache.set(self.user.post_count.cache_key, 100)
        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.public_forum.slug, postdata, 0, 0
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.public_forum.slug, postdata, 1, 1, submit=True
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        self.assertInHTML(
            'Your submission needs approval by a team member',
            response.content.decode(),
            count=0,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_newtopic_user_spam_non_public(self):
        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 1, 1, submit=True
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        self.assertContains(
            response, 'Your submission needs approval by a team member', count=0
        )

    def test_newtopic_with_file(self):
        self.client.login(username='admin', password='admin')
        # Test file upload
        with open(path.join(path.dirname(__file__), 'test_attachment.png'), 'rb') as f:
            postdata = {
                'attachment': f,
                'filename': 'newpost_file_name.png',
                'comment': 'newpost file comment',
                'attach': True,
            }
            response = self.post_request(
                '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0, attachments=1
            )
        att = Attachment.objects.get()
        self.assertAttachmentInHTML(att, response)

        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'attachments': str(att.pk),
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0, attachments=1
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            1,
            1,
            attachments=1,
            submit=True,
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        content = response.content.decode()
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>', content, count=1
        )
        att = Attachment.objects.get()
        self.assertInHTML(
            f'<li><a href="{att.get_absolute_url()}" type="image/png">newpost_file_name.png (273 Bytes) <br> newpost file comment </a></li>',
            content,
            count=1,
        )

    def test_newtopic_with_multiple_files(self):
        self.client.login(username='admin', password='admin')
        # Test file upload #1
        with open(path.join(path.dirname(__file__), 'test_attachment.png'), 'rb') as f1:
            postdata = {
                'attachment': f1,
                'filename': 'newpost_file_name.png',
                'comment': 'newpost file comment',
                'attach': True,
            }
            self.post_request(
                '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0, attachments=1
            )
        att1 = Attachment.objects.get()

        # Test file upload #2
        with open(
            path.join(path.dirname(__file__), 'test_attachment2.png'), 'rb'
        ) as f2:
            postdata = {
                'attachment': f2,
                'filename': 'newpost_second_file.png',
                'comment': 'newpost comment for file 2',
                'attachments': str(att1.pk),
                'attach': True,
            }
            response = self.post_request(
                '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0, attachments=2
            )

        # Verify that the attachments exist
        att1, att2 = Attachment.objects.all()
        self.assertAttachmentInHTML(att1, response)
        self.assertAttachmentInHTML(att2, response)

        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'attachments': '%d,%d' % (att1.pk, att2.pk),
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug, postdata, 0, 0, attachments=2
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            1,
            1,
            attachments=2,
            submit=True,
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>',
            response.content.decode(),
            count=1,
        )
        att1, att2 = Attachment.objects.all()
        content = response.content.decode()
        self.assertInHTML(
            f'<li><a href="{att1.get_absolute_url()}" type="image/png">newpost_file_name.png (273 Bytes) <br> newpost file comment </a></li>',
            content,
            count=1,
        )
        self.assertInHTML(
            f'<li><a href="{att2.get_absolute_url()}" type="image/png">newpost_second_file.png (276 Bytes) <br> newpost comment for file 2</a></li>',
            content,
            count=1,
        )

    def test_newtopic_with_poll(self):
        self.client.login(username='admin', password='admin')
        # Add first poll
        postdata = {
            'question': 'What shall I ask?',
            'options': ['this', 'that'],
            'add_poll': True,
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=1,
            polloptions=2,
        )
        poll = Poll.objects.get()
        pattern = (
            '<li>%(q)s<button name="delete_poll" value="%(pk)d">Delete</button></li>'
        )
        self.assertInHTML(
            pattern % {'q': poll.question, 'pk': poll.pk},
            response.content.decode(),
            count=1,
        )

        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'polls': str(poll.pk),
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=1,
            polloptions=2,
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            1,
            1,
            polls=1,
            polloptions=2,
            submit=True,
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/newpost-title/')
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>',
            response.content.decode(),
            count=1,
        )
        poll = Poll.objects.get()
        opt1, opt2 = PollOption.objects.all()
        pattern = '<tr><td><input type="radio" name="poll_%(poll_pk)d" id="option_%(opt_pk)d" value="%(opt_pk)d"/><label for="option_%(opt_pk)d">%(opt)s</label></td></tr>'
        content = response.content.decode()
        self.assertInHTML(
            '<caption>%(question)s</caption>' % {'question': poll.question},
            content,
            count=1,
        )
        self.assertInHTML(
            pattern % {'poll_pk': poll.pk, 'opt': opt1.name, 'opt_pk': opt1.pk},
            content,
            count=1,
        )
        self.assertInHTML(
            pattern % {'poll_pk': poll.pk, 'opt': opt2.name, 'opt_pk': opt2.pk},
            content,
            count=1,
        )

    def test_newtopic_with_multiple_polls(self):
        self.client.login(username='admin', password='admin')
        # Test add poll #1
        postdata = {
            'question': 'What shall I ask?',
            'options': ['this', 'that'],
            'add_poll': True,
        }
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=1,
            polloptions=2,
        )
        poll1 = Poll.objects.get()

        # Test add poll #2
        postdata = {
            'question': 'Ask something else!',
            'options': ['Lorem', 'Ipsum'],
            'add_poll': True,
            'polls': str(poll1.pk),
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=2,
            polloptions=4,
        )

        # Verify that the polls exist
        poll1, poll2 = Poll.objects.all()
        pattern = (
            '<li>%(q)s<button name="delete_poll" value="%(pk)d">Delete</button></li>'
        )
        content = response.content.decode()
        self.assertInHTML(
            pattern % {'q': poll1.question, 'pk': poll1.pk}, content, count=1
        )
        self.assertInHTML(
            pattern % {'q': poll2.question, 'pk': poll2.pk}, content, count=1
        )

        # Test preview
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'polls': '%d,%d' % (poll1.pk, poll2.pk),
        }
        response = self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=2,
            polloptions=4,
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        # The assert calls are inside the function self.post_request()
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            1,
            1,
            polls=2,
            polloptions=4,
            submit=True,
        )

    def test_vote_in_poll(self):
        self.client.login(username='admin', password='admin')
        # Add first poll
        postdata = {
            'question': 'What shall I ask?',
            'options': ['this', 'that'],
            'add_poll': True,
        }
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            0,
            0,
            polls=1,
            polloptions=2,
        )
        poll = Poll.objects.get()

        # create topic for poll
        postdata = {
            'title': 'newpost_title',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'polls': str(poll.pk),
        }
        self.post_request(
            '/forum/%s/newtopic/' % self.forum.slug,
            postdata,
            1,
            1,
            polls=1,
            polloptions=2,
            submit=True,
        )

        # submit vote
        postdata = {'poll_%s' % poll.id: poll.options.first().id, 'vote': 'submit'}
        self.client.post('/topic/newpost-title/', postdata)
        self.assertEqual(poll.votes, 1)

        response = self.client.get('/topic/newpost-title/?action=vote_results')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '[ 1 ]')
        self.assertContains(response, '1 vote')

    def test_new_post(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='admin', password='admin')
        # Test preview
        postdata = {
            'text': 'newpost text',
        }
        response = self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 1)
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 2, submit=True)

        # Test that the data is in the database
        self.assertEqual(
            Topic.objects.get(pk=topic.pk).last_post.text,
            'newpost text',
        )

    def test_new_post__text_whitespace_not_stripped(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(text='first post', author=self.admin, topic=topic)

        self.client.login(username='admin', password='admin')
        text = ' * a \n * b\n'
        postdata = {
            'text': text,
        }

        # Test send
        self.post_request(f'/topic/{topic.slug}/reply/', postdata, 1, 2, submit=True)

        # Test that the data is in the database
        topic.refresh_from_db()
        self.assertEqual(
            topic.last_post.text,
            text,
        )

    def test_new_post_user(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        # Test preview
        postdata = {
            'text': 'newpost text',
        }
        response = self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 1)
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 2, submit=True)

        # Test that the data is in the database
        self.assertEqual(
            Topic.objects.get(pk=topic.pk).last_post.text,
            'newpost text',
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_new_post_user_spam(self):
        topic = Topic.objects.create(
            title='topic', author=self.admin, forum=self.public_forum
        )
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'text': 'newpost text',
        }
        response = self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 1)
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML(
            '<div class="message info">Your submission needs approval by a '
            'team member and is hidden meanwhile. Please be patient, we will '
            'get to it as soon as possible. </div>',
            content,
            count=1,
        )
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>', content, count=1
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_new_post_frequent_user_spam(self):
        # frequent users (>100 posts) should be excluded from spam detection
        cache.set(self.user.post_count.cache_key, 100)
        topic = Topic.objects.create(
            title='topic', author=self.admin, forum=self.public_forum
        )
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'text': 'newpost text',
        }
        response = self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 1)
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            'Your submission needs approval by a team member',
            response.content.decode(),
            count=0,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_new_post_user_spam_non_public(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'text': 'newpost text',
        }
        response = self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 1)
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request('/topic/%s/reply/' % topic.slug, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertContains(
            response, 'Your submission needs approval by a team member', count=0
        )
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>',
            response.content.decode(),
            count=1,
        )

    def test_new_post_with_file(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='admin', password='admin')
        # Test file upload
        with open(path.join(path.dirname(__file__), 'test_attachment.png'), 'rb') as f:
            postdata = {
                'attachment': f,
                'filename': 'newpost_file_name.png',
                'comment': 'newpost file comment',
                'attach': True,
            }
            response = self.post_request(
                '/topic/%s/reply/' % topic.slug, postdata, 1, 1, attachments=1
            )
        att = Attachment.objects.get()
        self.assertAttachmentInHTML(att, response)

        # Test preview
        postdata = {
            'text': 'newpost text',
            'attachments': str(att.pk),
        }
        response = self.post_request(
            '/topic/%s/reply/' % topic.slug, postdata, 1, 1, attachments=1
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/topic/%s/reply/' % topic.slug, postdata, 1, 2, attachments=1, submit=True
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>', content, count=1
        )
        att = Attachment.objects.get()
        self.assertInHTML(
            f'<li><a href="{att.get_absolute_url()}" type="image/png">newpost_file_name.png (273 Bytes) <br> newpost file comment </a></li>',
            content,
            count=1,
        )

    def test_new_post_with_multiple_files(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='admin', password='admin')
        # Test file upload #1
        with open(path.join(path.dirname(__file__), 'test_attachment.png'), 'rb') as f1:
            postdata = {
                'attachment': f1,
                'filename': 'newpost_file_name.png',
                'comment': 'newpost file comment',
                'attach': True,
            }
            self.post_request(
                '/topic/%s/reply/' % topic.slug, postdata, 1, 1, attachments=1
            )
        att1 = Attachment.objects.get()

        # Test file upload #2
        with open(
            path.join(path.dirname(__file__), 'test_attachment2.png'), 'rb'
        ) as f2:
            postdata = {
                'attachment': f2,
                'filename': 'newpost_second_file.png',
                'comment': 'newpost comment for file 2',
                'attachments': str(att1.pk),
                'attach': True,
            }
            response = self.post_request(
                '/topic/%s/reply/' % topic.slug, postdata, 1, 1, attachments=2
            )

        # Verify that the attachments exist
        att1, att2 = Attachment.objects.all()
        self.assertAttachmentInHTML(att1, response)
        self.assertAttachmentInHTML(att2, response)

        # Test preview
        postdata = {
            'text': 'newpost text',
            'attachments': '%d,%d' % (att1.pk, att2.pk),
        }
        response = self.post_request(
            '/topic/%s/reply/' % topic.slug, postdata, 1, 1, attachments=2
        )
        self.assertPreviewInHTML('newpost text', response)

        # Test send
        self.post_request(
            '/topic/%s/reply/' % topic.slug, postdata, 1, 2, attachments=2, submit=True
        )

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            '<div class="text"><p>newpost text</p></div>',
            response.content.decode(),
            count=1,
        )
        att1, att2 = Attachment.objects.all()
        content = response.content.decode()
        self.assertInHTML(
            f'<li><a href="{att1.get_absolute_url()}" type="image/png">newpost_file_name.png (273 Bytes) <br> newpost file comment </a></li>',
            content,
            count=1,
        )
        self.assertInHTML(
            f'<li><a href="{att2.get_absolute_url()}" type="image/png">newpost_second_file.png (276 Bytes) <br> newpost comment for file 2</a></li>',
            content,
            count=1,
        )

    def test_edit_post(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        post = Post.objects.create(
            text='second post', author=self.admin, position=1, topic=topic
        )

        self.client.login(username='admin', password='admin')
        # Test preview
        postdata = {
            'text': 'editpost text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2)
        self.assertPreviewInHTML('editpost text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            '<div class="text"><p>editpost text</p></div>',
            response.content.decode(),
            count=1,
        )

    def test_edit_post_user(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        post = Post.objects.create(
            text='second post', author=self.user, position=1, topic=topic
        )

        self.client.login(username='user', password='user')
        # Test preview
        postdata = {
            'text': 'editpost text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2)
        self.assertPreviewInHTML('editpost text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            '<div class="text"><p>editpost text</p></div>',
            response.content.decode(),
            count=1,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_edit_post_user_spam(self):
        # Edited posts are never considered spam, not even from users
        topic = Topic.objects.create(
            title='topic', author=self.admin, forum=self.public_forum
        )
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        post = Post.objects.create(
            text='second post', author=self.user, position=1, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'text': 'editpost text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2)
        self.assertPreviewInHTML('editpost text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            '<div class="text"><p>editpost text</p></div>',
            response.content.decode(),
            count=1,
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_edit_post_user_spam_non_public(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        post = Post.objects.create(
            text='second post', author=self.user, position=1, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'text': 'editpost text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2)
        self.assertPreviewInHTML('editpost text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertContains(
            response, 'Your submission needs approval by a team member', count=0
        )
        self.assertInHTML(
            '<div class="text"><p>editpost text</p></div>',
            response.content.decode(),
            count=1,
        )

    def test_edit_post_remove_attachments(self):
        test_attachment1 = 'test_attachment.png'
        test_attachment2 = 'test_attachment2.png'
        self.client.login(username='admin', password='admin')

        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        post = Post.objects.create(
            text='second post', author=self.admin, position=1, topic=topic
        )

        basedir = path.join(settings.MEDIA_ROOT, 'forum', 'attachments', '00', '00')
        if not path.exists(basedir):
            makedirs(basedir)
        new_file1 = path.join(basedir, test_attachment1)
        shutil.copy(path.join(path.dirname(__file__), test_attachment1), new_file1)
        new_file2 = path.join(basedir, test_attachment2)
        shutil.copy(path.join(path.dirname(__file__), test_attachment2), new_file2)

        att1 = Attachment.objects.create(
            name=test_attachment1,
            file=path.relpath(new_file1, start=settings.MEDIA_ROOT),
            mimetype='image/png',
            post=post,
        )
        att2 = Attachment.objects.create(
            name=test_attachment2,
            file=path.relpath(new_file2, start=settings.MEDIA_ROOT),
            mimetype='image/png',
            post=post,
        )
        # FIXME: Move this stuff to the model!
        post.has_attachments = True
        post.save(update_fields=['has_attachments'])

        # Test existing data
        with translation.override('en-us'):
            response = self.client.get('/post/%d/edit/' % post.pk)
        self.assertEqual(Topic.objects.count(), 1)
        self.assertEqual(Post.objects.count(), 2)
        self.assertEqual(Attachment.objects.count(), 2)
        self.assertAttachmentInHTML(att1, response)
        self.assertAttachmentInHTML(att2, response)

        # Test attachment deletion 1
        postdata = {
            'delete_attachment': str(att1.pk),
            'attachments': '%d,%d' % (att1.pk, att2.pk),
            'text': 'edit 1',
        }

        with translation.override('en-us'):
            response = self.client.post('/post/%d/edit/' % post.pk, postdata)
        self.assertEqual(Topic.objects.count(), 1)
        self.assertEqual(Post.objects.count(), 2)
        self.assertEqual(Attachment.objects.count(), 1)
        self.assertTrue(Post.objects.get(pk=post.pk).has_attachments)
        self.assertInHTML(
            '<textarea id="id_text" rows="10" cols="40" name="text">edit 1</textarea>',
            response.content.decode(),
        )
        self.assertAttachmentInHTML(att2, response)

        # Test attachment deletion 2
        postdata = {
            'delete_attachment': str(att2.pk),
            'attachments': att2.pk,
            'text': 'edit 2',
        }

        with translation.override('en-us'):
            response = self.client.post('/post/%d/edit/' % post.pk, postdata)
        self.assertEqual(Topic.objects.count(), 1)
        self.assertEqual(Post.objects.count(), 2)
        self.assertEqual(Attachment.objects.count(), 0)
        self.assertTrue(Post.objects.get(pk=post.pk).has_attachments)
        self.assertInHTML(
            '<textarea id="id_text" rows="10" cols="40" name="text">edit 2</textarea>',
            response.content.decode(),
        )

        postdata = {
            'text': 'edit 3',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2)
        self.assertPreviewInHTML('edit 3', response)
        self.assertTrue(Post.objects.get(pk=post.pk).has_attachments)

        # We must submit the entire form since deleting an attachment does not update the has_attachments information
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 2, submit=True)
        self.assertFalse(Post.objects.get(pk=post.pk).has_attachments)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertInHTML(
            '<div class="text"><p>edit 3</p></div>', response.content.decode(), count=1
        )

    def test_edit__delete_missing_attachment(self):
        topic = Topic.objects.create(forum=self.forum, author=self.user)
        post = Post.objects.create(author=self.user, topic=topic)

        self.client.login(username='admin', password='admin')

        response = self.client.post(
            f'/post/{post.pk}/edit/',
            {'delete_attachment': '999999'},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'The attachment with the ID “999999” does not exist.'
        )

    def test_edit_first_post(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        post = Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )

        self.client.login(username='admin', password='admin')
        # Test preview
        postdata = {
            'title': 'edited title',
            'text': 'edited text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1)
        content = response.content.decode()
        self.assertInHTML(
            '<input type="text" name="title" value="edited title" spellcheck="true" maxlength="100" required id="id_title">',
            content,
        )
        self.assertPreviewInHTML('edited text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML('<h2>edited title</h2>', content, count=1)
        self.assertInHTML(
            '<div class="text"><p>edited text</p></div>', content, count=1
        )

    def test_edit_first_post_user(self):
        topic = Topic.objects.create(title='topic', author=self.user, forum=self.forum)
        post = Post.objects.create(
            text='first post', author=self.user, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        # Test preview
        postdata = {
            'title': 'edited title',
            'text': 'edited text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1)
        self.assertInHTML(
            '<input type="text" name="title" value="edited title" spellcheck="true" maxlength="100" required id="id_title">',
            response.content.decode(),
        )
        self.assertPreviewInHTML('edited text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML('<h2>edited title</h2>', content, count=1)
        self.assertInHTML(
            '<div class="text"><p>edited text</p></div>', content, count=1
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_edit_first_post_user_spam(self):
        # Edited posts are never considered spam, not even from users
        topic = Topic.objects.create(
            title='topic', author=self.user, forum=self.public_forum
        )
        post = Post.objects.create(
            text='first post', author=self.user, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'edited title',
            'text': 'edited text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1)
        self.assertInHTML(
            '<input type="text" name="title" value="edited title" spellcheck="true" maxlength="100" required id="id_title">',
            response.content.decode(),
        )
        self.assertPreviewInHTML('edited text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML('<h2>edited title</h2>', content, count=1)
        self.assertInHTML(
            '<div class="text"><p>edited text</p></div>', content, count=1
        )

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True)
    def test_edit_first_post_user_spam_non_public(self):
        topic = Topic.objects.create(title='topic', author=self.user, forum=self.forum)
        post = Post.objects.create(
            text='first post', author=self.user, position=0, topic=topic
        )

        self.client.login(username='user', password='user')
        self.make_valid_key()
        self.make_spam()
        # Test preview
        postdata = {
            'title': 'edited title',
            'text': 'edited text',
        }
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1)
        self.assertInHTML(
            '<input type="text" name="title" value="edited title" spellcheck="true" maxlength="100" required id="id_title">',
            response.content.decode(),
        )
        self.assertPreviewInHTML('edited text', response)

        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        self.assertContains(
            response, 'Your submission needs approval by a team member', count=0
        )
        self.assertInHTML(
            '<div class="text"><p>edited text</p></div>',
            response.content.decode(),
            count=1,
        )

    def test_edit_first_post_remove_polls(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        post = Post.objects.create(
            text='first post', author=self.admin, position=0, topic=topic
        )
        poll1 = Poll.objects.create(question='some first question', topic=topic)
        poll2 = Poll.objects.create(question='some second question', topic=topic)
        PollOption.objects.create(poll=poll1, name='option11')
        PollOption.objects.create(poll=poll1, name='option12')
        PollOption.objects.create(poll=poll2, name='option21')
        PollOption.objects.create(poll=poll2, name='option22')

        self.client.login(username='admin', password='admin')
        with translation.override('en-us'):
            response = self.client.get('/post/%d/edit/' % post.pk)
        pattern = (
            '<li>%(q)s<button name="delete_poll" value="%(pk)d">Delete</button></li>'
        )
        content = response.content.decode()
        self.assertInHTML(
            pattern % {'q': poll1.question, 'pk': poll1.pk}, content, count=1
        )
        self.assertInHTML(
            pattern % {'q': poll2.question, 'pk': poll2.pk}, content, count=1
        )

        postdata = {
            'title': 'edited title',
            'text': 'edited text',
            'polls': '%d,%d' % (poll1.pk, poll2.pk),
            'delete_poll': str(poll1.pk),
        }
        with translation.override('en-us'):
            response = self.client.post('/post/%d/edit/' % post.pk, postdata)
        self.assertEqual(Topic.objects.count(), 1)
        self.assertEqual(Post.objects.count(), 1)
        self.assertEqual(Poll.objects.count(), 1)
        self.assertEqual(PollOption.objects.count(), 2)
        pattern = (
            '<li>%(q)s<button name="delete_poll" value="%(pk)d">Delete</button></li>'
        )
        content = response.content.decode()
        self.assertInHTML(
            pattern % {'q': poll2.question, 'pk': poll2.pk}, content, count=1
        )
        self.assertInHTML(
            '<input type="text" name="title" value="edited title" spellcheck="true" maxlength="100" required id="id_title">',
            content,
        )

        postdata = {
            'title': 'edited title 2',
            'text': 'edited text 2',
            'polls': str(poll2.pk),
            'delete_poll': str(poll2.pk),
        }
        with translation.override('en-us'):
            response = self.client.post('/post/%d/edit/' % post.pk, postdata)
        self.assertEqual(Topic.objects.count(), 1)
        self.assertEqual(Post.objects.count(), 1)
        self.assertEqual(Poll.objects.count(), 0)
        self.assertEqual(PollOption.objects.count(), 0)
        self.assertInHTML(
            '<input type="text" name="title" value="edited title 2" spellcheck="true" maxlength="100" required id="id_title">',
            response.content.decode(),
        )

        postdata = {
            'title': 'edited title 3',
            'text': 'edited text 3',
        }
        # Test send
        response = self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1)
        self.assertPreviewInHTML('edited text 3', response)

        postdata = {
            'title': 'edited title 4',
            'text': 'edited text 4',
        }
        # Test send
        self.post_request('/post/%d/edit/' % post.pk, postdata, 1, 1, submit=True)

        # Check for rendered post
        with translation.override('en-us'):
            response = self.client.get('/topic/%s/' % topic.slug)
        content = response.content.decode()
        self.assertInHTML('<h2>edited title 4</h2>', content, count=1)
        self.assertInHTML(
            '<div class="text"><p>edited text 4</p></div>', content, count=1
        )

    def test_reply_cancel__anonymous(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        response = self.client.post(
            f'/topic/{topic.slug}/reply/',
            {'cancel': 'yes'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_reply_cancel(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        Post.objects.create(
            text='First post3', author=self.user, topic=topic, position=0
        )

        self.client.force_login(self.admin)
        response = self.client.post(
            f'/topic/{topic.slug}/reply/',
            {'cancel': 'yes'},
            follow=True,
        )
        self.assertRedirects(response, url_for(topic))

    def test_reply_locked_topic(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        topic.locked = True
        topic.save()

        self.client.force_login(self.user)
        response = self.client.get(f'/topic/{topic.slug}/reply/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], href('forum', 'topic', 'topic'))

    def test_hidden_topic_reply(self):
        """A normal user should not be allowed to reply to a hidden topic."""
        topic = Topic.objects.create(
            title='topic', author=self.admin, forum=self.forum, hidden=True
        )
        self.client.force_login(self.user)

        response = self.client.get(f'/topic/{topic.slug}/reply/', follow=True)
        self.assertRedirects(response, url_for(topic), target_status_code=403)

    def test_hidden_topic_author_reply(self):
        """The author of a topic should not be allowed to reply to a hidden topic."""
        topic = Topic.objects.create(
            title='topic', author=self.user, forum=self.forum, hidden=True
        )
        post = Post.objects.create(
            text='First post123', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.user)

        response = self.client.get(f'/topic/{topic.slug}/reply/', follow=True)
        self.assertContains(response, post.text)
        self.assertContains(
            response, 'You cannot reply in this topic because it is hidden.'
        )
        self.assertRedirects(response, url_for(topic))

        response = self.client.post(
            f'/topic/{topic.slug}/reply/',
            data={'text': 'test 1 text', 'send': True},
            follow=True,
        )
        self.assertContains(
            response, 'You cannot reply in this topic because it is hidden.'
        )
        self.assertRedirects(response, url_for(topic))
        self.assertEqual(topic.posts.count(), 1)

    def test_hidden_topic_view_for_author_and_moderator(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        topic.hidden = True
        topic.save()

        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_viewtopic_last_page(self):
        topic = Topic.objects.create(title='topic', author=self.admin, forum=self.forum)
        response = self.client.get(f'/topic/{topic.slug}/last/')
        self.assertEqual(response.status_code, 302)

        response = self.client.get(f'/topic/{topic.slug}/2/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_viewtopic_hidden_topic_regular_user(self):
        topic = Topic.objects.create(
            title='topic15689', author=self.admin, forum=self.forum, hidden=True
        )

        self.client.force_login(self.user)
        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 403)

    def test_viewtopic_hidden_topic_author(self):
        topic = Topic.objects.create(
            title='topi c15689', author=self.user, forum=self.forum, hidden=True
        )
        Post.objects.create(
            text='First post', author=self.user, topic=topic, position=0
        )

        self.client.force_login(self.user)
        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, topic.title)

    def test_viewtopic_hidden_topic_moderator(self):
        topic = Topic.objects.create(
            title='hidden topic', author=self.admin, forum=self.forum, hidden=True
        )
        Post.objects.create(text='Hidden post', author=self.admin, topic=topic)
        self.client.force_login(self.admin)

        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This topic is not visible for regular users.')

    def test_viewtopic_team_icon(self):
        topic = Topic.objects.create(
            title='Public topic', author=self.user, forum=self.public_forum
        )
        Post.objects.create(
            text='Public post', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.admin)

        with patch('inyoka.forum.views.storage', {'team_icon': 'team.png'}):
            response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['team_icon_url'], href('media', 'team.png'))

    def test_viewtopic_splitposts(self):
        topic = Topic.objects.create(
            title='Public topic', author=self.user, forum=self.public_forum
        )
        post = Post.objects.create(
            text='Public post', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.admin)

        self.client.get(
            '/',
            {
                '__service__': 'forum.mark_topic_split_point',
                'post': post.pk,
                'topic': topic.slug,
            },
        )

        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['marked_split_posts'], [str(post.pk)])

    def test_viewtopic_anonymous_user(self):
        topic = Topic.objects.create(
            title='Public topic', author=self.user, forum=self.public_forum
        )
        Post.objects.create(text='Public post', author=self.user, topic=topic)
        self.client.logout()

        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertEqual(response.status_code, 200)

    def test_viewtopic_redirects_for_unread_welcome_message(self):
        self.forum.welcome_title = 'Welcome'
        self.forum.welcome_text = 'Read this'
        self.forum.save()
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        Post.objects.create(text='First post', author=self.admin, topic=topic)
        self.client.force_login(self.admin)

        response = self.client.get(f'/topic/{topic.slug}/')

        self.assertRedirects(
            response,
            url_for(self.forum, 'welcome'),
            fetch_redirect_response=False,
        )

    def test_viewtopic_last_page_redirects_to_last_page(self):
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        Post.objects.create(text='First post', author=self.admin, topic=topic)
        self.client.force_login(self.admin)

        response = self.client.get(f'/topic/{topic.slug}/last/')

        self.assertRedirects(response, url_for(topic), fetch_redirect_response=False)

    def test_vote_requires_permission(self):
        topic = Topic.objects.create(
            title='Topic with poll', author=self.admin, forum=self.public_forum
        )
        Post.objects.create(text='First post', author=self.admin, topic=topic)
        topic.has_poll = True
        topic.save()
        poll = Poll.objects.create(question='Question', topic=topic)
        option = PollOption.objects.create(poll=poll, name='Option')
        self.client.force_login(self.user)

        response = self.client.post(
            f'/topic/{topic.slug}/', {'vote': 'submit', f'poll_{poll.pk}': option.pk}
        )

        self.assertEqual(response.status_code, 403)

    def test_vote_multiple_and_single_polls(self):
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        Post.objects.create(text='First post', author=self.admin, topic=topic)
        topic.has_poll = True
        topic.save()
        multiple = Poll.objects.create(
            question='Multiple', topic=topic, multiple_votes=True
        )
        multiple_options = [
            PollOption.objects.create(poll=multiple, name=name)
            for name in ('One', 'Two')
        ]
        participated = Poll.objects.create(question='Already voted', topic=topic)
        participated_option = PollOption.objects.create(
            poll=participated, name='Already'
        )
        PollVote.objects.create(poll=participated, voter=self.admin)
        ended = Poll.objects.create(
            question='Ended', topic=topic, end_time=timezone.now() - timedelta(days=1)
        )
        ended_option = PollOption.objects.create(poll=ended, name='Ended option')
        empty = Poll.objects.create(question='No vote', topic=topic)
        PollOption.objects.create(poll=empty, name='No selection')
        self.client.force_login(self.admin)

        response = self.client.post(
            f'/topic/{topic.slug}/',
            {
                'vote': 'submit',
                f'poll_{multiple.pk}': [option.pk for option in multiple_options],
                f'poll_{participated.pk}': participated_option.pk,
                f'poll_{ended.pk}': ended_option.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(multiple.options.order_by('pk').values_list('votes', flat=True)),
            [1, 1],
        )
        self.assertEqual(participated.options.get().votes, 0)
        self.assertEqual(ended.options.get().votes, 0)
        self.assertEqual(empty.options.get().votes, 0)
        self.assertContains(response, 'The poll already ended.')

    def test_quote_hidden_post_as_moderator(self):
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        post = Post.objects.create(
            text='Hidden post', author=self.admin, topic=topic, hidden=True
        )
        self.client.force_login(self.admin)

        response = self.client.get(f'/post/{post.pk}/quote/')

        self.assertEqual(response.status_code, 200)

    def test_cancel_newtopic(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            f'/forum/{self.forum.slug}/newtopic/', {'cancel': 'yes'}
        )

        self.assertRedirects(
            response, url_for(self.forum), fetch_redirect_response=False
        )

    def test_cancel_quote(self):
        self.client.force_login(self.admin)
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        post = Post.objects.create(text='Quote source', author=self.admin, topic=topic)

        response = self.client.post(f'/post/{post.pk}/quote/', {'cancel': 'yes'})

        self.assertRedirects(
            response, href('forum', 'post', post.pk), fetch_redirect_response=False
        )

    def test_locked_post_edit_message(self):
        topic = Topic.objects.create(title='Topic', author=self.admin, forum=self.forum)
        post = Post.objects.create(text='Post', author=self.admin, topic=topic)
        self.client.force_login(self.admin)

        with patch.object(Post, 'lock', return_value='another user'):
            response = self.client.get(f'/post/{post.pk}/edit/')

        self.assertContains(response, 'currently being edited by “another user”')

    def test_locked_topic_reply_by_moderator(self):
        topic = Topic.objects.create(
            title='Locked topic', author=self.admin, forum=self.forum, locked=True
        )
        Post.objects.create(text='First post', author=self.admin, topic=topic)
        self.client.force_login(self.admin)

        response = self.client.get(f'/topic/{topic.slug}/reply/')

        self.assertContains(response, 'You are replying to a locked topic.')

    def test_duplicate_newtopic_redirects_to_existing_topic(self):
        existing_topic = Topic.objects.create(
            title='Existing topic', author=self.admin, forum=self.forum
        )
        Post.objects.create(
            text='Duplicate text', author=self.admin, topic=existing_topic
        )
        self.client.force_login(self.admin)

        response = self.client.post(
            f'/forum/{self.forum.slug}/newtopic/',
            {
                'title': 'Duplicate topic',
                'text': 'Duplicate text',
                'send': 'yes',
            },
            follow=True,
        )

        self.assertRedirects(response, url_for(existing_topic))
        self.assertContains(
            response,
            'This topic was already created. Please think about editing your topic before creating a new one.',
        )

    def test_non_moderator_cannot_mark_newtopic_sticky(self):
        self.client.force_login(self.user)

        response = self.client.post(
            f'/forum/{self.public_forum.slug}/newtopic/',
            {
                'title': 'Sticky topic',
                'text': 'Post text',
                'sticky': 'on',
                'send': 'yes',
            },
            follow=True,
        )

        self.assertContains(
            response, 'You are not allowed to mark this topic as "important".'
        )
        self.assertFalse(Topic.objects.get(title='Sticky topic').sticky)

    @responses.activate
    @override_settings(INYOKA_USE_AKISMET=True, WIKI_DISCUSSION_FORUM='public-forum')
    @patch('inyoka.forum.views.send_discussion_notification')
    def test_spam_wiki_discussion_skips_notification(self, send_notification):
        page = Page.objects.create(
            'ExistingPage', 'Existing page text', user=self.admin
        )
        self.client.force_login(self.user)
        self.make_valid_key()
        self.make_spam()

        response = self.client.post(
            f'/new_discussion/{page.name}/',
            {
                'title': page.name,
                'text': 'spam discussion',
                'ubuntu_distro': constants.get_distro_choices()[2][0],
                'send': 'yes',
            },
        )

        self.assertEqual(response.status_code, 302)
        send_notification.assert_not_called()
        page.refresh_from_db()
        self.assertTrue(page.topic.hidden)

    def test_posting_disabled(self):
        with override_settings(FORUM_DISABLE_POSTING=True):
            response = self.client.get(
                f'/forum/{self.forum.slug}/newtopic/', follow=True
            )

        self.assertRedirects(response, href('forum'))
        self.assertContains(response, 'Post functionality is currently disabled.')

    def test_newtopic_rejects_category(self):
        response = self.client.get(f'/forum/{self.category.slug}/newtopic/')

        self.assertEqual(response.status_code, 404)

    def test_add_poll_option_duration_and_delete_unbound_poll(self):
        self.client.force_login(self.admin)
        path_newtopic = f'/forum/{self.forum.slug}/newtopic/'

        response = self.client.post(
            path_newtopic,
            {
                'question': 'Question',
                'options': ['One', 'Two'],
                'duration': '2',
                'add_poll': 'yes',
            },
        )
        poll = Poll.objects.get()
        self.assertGreater(poll.end_time, timezone.now())

        response = self.client.post(path_newtopic, {'add_option': 'yes'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['options']), 3)

        response = self.client.post(path_newtopic, {'delete_poll': str(poll.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Poll.objects.filter(pk=poll.pk).exists())

        response = self.client.post(path_newtopic, {'delete_poll': '999999'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The poll to delete does not exist')

    def test_invalid_attachment_form(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            f'/forum/{self.forum.slug}/newtopic/', {'attach': 'yes'}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['attach_form'].errors['attachment'],
            ['This field is required. Please also check the size of the file. Upload limit is 2.5 MiB.'],
        )

    def test_attachment_upload_duplicate_override_delete_and_save(self):
        self.client.force_login(self.admin)
        path_newtopic = f'/forum/{self.forum.slug}/newtopic/'
        attachment_path = path.join(path.dirname(__file__), 'test_attachment.png')

        with open(attachment_path, 'rb') as uploaded_file:
            response = self.client.post(
                path_newtopic,
                {
                    'attachment': uploaded_file,
                    'filename': 'repeat.png',
                    'attach': 'yes',
                },
            )
        attachment = Attachment.objects.get()
        self.assertContains(response, 'was added successfully')

        with open(attachment_path, 'rb') as uploaded_file:
            response = self.client.post(
                path_newtopic,
                {
                    'attachment': uploaded_file,
                    'filename': 'repeat.png',
                    'attachments': str(attachment.pk),
                    'attach': 'yes',
                },
            )
        self.assertContains(response, 'does already exist')
        self.assertEqual(Attachment.objects.count(), 1)

        with open(attachment_path, 'rb') as uploaded_file:
            response = self.client.post(
                path_newtopic,
                {
                    'attachment': uploaded_file,
                    'filename': 'repeat.png',
                    'override': 'yes',
                    'attachments': str(attachment.pk),
                    'attach': 'yes',
                },
            )
        attachment = Attachment.objects.get()
        self.assertContains(response, 'was added successfully')

        response = self.client.post(
            path_newtopic,
            {
                'attachments': str(attachment.pk),
                'delete_attachment': str(attachment.pk),
            },
        )
        self.assertFalse(Attachment.objects.exists())

        with open(attachment_path, 'rb') as uploaded_file:
            self.client.post(
                path_newtopic,
                {
                    'attachment': uploaded_file,
                    'filename': 'attached.png',
                    'attach': 'yes',
                },
            )
        attachment = Attachment.objects.get()
        response = self.client.post(
            path_newtopic,
            {
                'title': 'Topic with attachment',
                'text': 'Post text',
                'attachments': str(attachment.pk),
                'send': 'yes',
            },
        )

        self.assertEqual(response.status_code, 302)
        attachment.refresh_from_db()
        self.assertIsNotNone(attachment.post_id)
        post = attachment.post

        response = self.client.post(
            f'/post/{post.pk}/edit/',
            {
                'title': post.topic.title,
                'text': 'Edited with attachment',
                'attachments': str(attachment.pk),
                'send': 'yes',
            },
        )
        self.assertEqual(response.status_code, 302)

    def test_handle_attachments_removes_deleted_id_from_selection(self):
        attachment_path = path.join(path.dirname(__file__), 'test_attachment.png')
        with open(attachment_path, 'rb') as uploaded_file:
            attachment = Attachment.create(
                'selected.png', uploaded_file, 'image/png', []
            )
        att_ids = [attachment.pk]
        request = RequestFactory().post('/', {'delete_attachment': str(attachment.pk)})
        request._messages = Mock()

        with patch.object(Attachment, 'delete') as delete_attachment:
            views.handle_attachments(request, None, att_ids)

        self.assertEqual(att_ids, [])
        delete_attachment.assert_called_once_with()

    def test_cancel_edit_without_target(self):
        request = RequestFactory().post('/', {'cancel': 'yes'})
        request.user = self.admin

        response = views.edit(request)

        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)

    def test_cancel_post_edit_unlocks_post(self):
        topic = Topic.objects.create(
            title='Test topic', author=self.admin, forum=self.forum
        )
        Post.objects.create(
            text='First post', author=self.admin, topic=topic, position=0
        )
        second_post = Post.objects.create(
            text='Second post', author=self.admin, topic=topic, position=1
        )
        self.client.force_login(self.admin)

        response = self.client.post(
            f'/post/{second_post.pk}/edit/',
            {'cancel': 'yes'},
        )
        self.assertRedirects(
            response, url_for(second_post), fetch_redirect_response=False
        )

    def test_edit_post_permission_denied(self):
        topic = Topic.objects.create(
            title='Test topic', author=self.admin, forum=self.forum
        )
        post = Post.objects.create(
            text='First post', author=self.admin, topic=topic, position=0
        )

        self.client.force_login(self.user)
        response = self.client.post(
            f'/post/{post.pk}/edit/',
            {'text': 'Changed'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], url_for(topic))

    def test_unknown_page_discussion_redirect(self):
        response = self.client.get('/new_discussion/Unknown%20Page/', follow=True)

        self.assertRedirects(response, href('wiki', 'wiki', 'create', 'Unknown_Page'))
        self.assertContains(response, 'does not exist. However, you can create it now.')

    def test_new_wiki_discussion_page__wiki_discussion_forum_missing(self):
        Page.objects.create('ExistingPage', 'Existing page text', user=self.admin)

        response = self.client.get('/new_discussion/ExistingPage/')
        self.assertContains(
            response, 'No discussion is linked yet to the article', status_code=404
        )

        response = self.client.post(
            '/new_discussion/ExistingPage/',
            {
                'title': 'Discussion',
                'text': 'Discussion text',
                'send': 'yes',
            },
            follow=True,
        )
        self.assertContains(
            response, 'No discussion is linked yet to the article', status_code=404
        )

    def test_new_wiki_discussion_page__anonymous(self):
        Page.objects.create('ExistingPage', 'Existing page text', user=self.admin)
        Forum.objects.create(name=settings.WIKI_DISCUSSION_FORUM, parent=self.category)

        response = self.client.get('/new_discussion/ExistingPage/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

        response = self.client.post(
            '/new_discussion/ExistingPage/',
            {
                'title': 'Discussion',
                'text': 'Discussion text',
                'send': 'yes',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_new_wiki_discussion_page__missing_permissions(self):
        self.client.force_login(self.user)
        Page.objects.create('ExistingPage', 'Existing page text', user=self.admin)

        Forum.objects.create(name=settings.WIKI_DISCUSSION_FORUM, parent=self.category)

        response = self.client.get('/new_discussion/ExistingPage/', follow=True)
        self.assertContains(
            response, 'No discussion is linked yet to the article', status_code=403
        )

        response = self.client.post(
            '/new_discussion/ExistingPage/',
            {
                'title': 'Discussion',
                'text': 'Discussion text',
                'send': 'yes',
            },
            follow=True,
        )
        self.assertContains(
            response, 'No discussion is linked yet to the article', status_code=403
        )

    def test_new_wiki_discussion_page(self):
        self.client.force_login(self.admin)
        page = Page.objects.create(
            'ExistingPage', 'Existing page text', user=self.admin
        )
        self.assertIsNone(page.topic)

        Forum.objects.create(name=settings.WIKI_DISCUSSION_FORUM, parent=self.category)

        response = self.client.get('/new_discussion/ExistingPage/', follow=True)
        self.assertContains(response, 'No discussion is linked yet to the article')
        self.assertNotContains(response, 'The post was saved successfully.')

        response = self.client.post(
            '/new_discussion/ExistingPage/',
            {
                'title': 'Discussion',
                'text': 'Discussion12356text',
                'send': 'yes',
            },
            follow=True,
        )
        self.assertContains(response, 'No discussion is linked yet to the article')
        self.assertContains(response, 'The post was saved successfully.')
        self.assertContains(response, 'Discussion12356text')

        page.refresh_from_db()
        self.assertIsNotNone(page.topic)

    def test_post_edit_locked(self):
        topic = Topic.objects.create(
            title='Test topic', author=self.user, forum=self.forum, locked=True
        )
        post = Post.objects.create(
            text='First post', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.admin)

        response = self.client.get(f'/post/{post.pk}/edit/')
        self.assertEqual(response.status_code, 200)

    def test_post_edit_locked__normal_user(self):
        topic = Topic.objects.create(
            title='Test topic', author=self.user, forum=self.forum, locked=True
        )
        post = Post.objects.create(
            text='First post', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.user)

        response = self.client.get(f'/post/{post.pk}/edit/', follow=True)
        self.assertRedirects(response, url_for(topic))
        self.assertContains(response, 'You cannot edit this post.')

    def test_post_edit_hidden_topic(self):
        topic = Topic.objects.create(
            title='Test topic', author=self.user, forum=self.forum, hidden=True
        )
        post = Post.objects.create(
            text='First post', author=self.user, topic=topic, position=0
        )
        self.client.force_login(self.admin)

        response = self.client.get(f'/post/{post.pk}/edit/')
        self.assertEqual(response.status_code, 200)

    def test_post_edit_hidden_post(self):
        topic = Topic.objects.create(
            title='Test topic',
            author=self.user,
            forum=self.forum,
        )
        post = Post.objects.create(
            text='First post', author=self.user, topic=topic, position=0, hidden=True
        )
        self.client.force_login(self.admin)

        response = self.client.get(f'/post/{post.pk}/edit/')
        self.assertEqual(response.status_code, 200)

    def test_quote_hidden_post_permission(self):
        topic = Topic.objects.create(
            title='Test topic',
            author=self.admin,
            forum=self.forum,
        )
        post = Post.objects.create(
            text='First post', author=self.admin, topic=topic, position=0, hidden=True
        )
        self.client.force_login(self.user)

        response = self.client.get(f'/post/{post.pk}/quote/')
        self.assertEqual(response.status_code, 403)


class TestWelcomeMessageView(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.com', 'user', False
        )
        self.forum_welcome = Forum.objects.create(
            slug='f-slug-welcome', welcome_title='test'
        )
        self.forum_no_welcome = Forum.objects.create(slug='f-slug-no-welcome')
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        for forum in (self.forum_welcome, self.forum_no_welcome):
            assign_perm('forum.view_forum', registered_group, forum)

    def test_post_accept(self):
        request = RequestFactory().post('/fake/', {'accept': True})
        request.user = self.user

        response = views.WelcomeMessageView.as_view()(request, slug='f-slug-welcome')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], url_for(self.forum_welcome))
        self.assertTrue(
            self.forum_welcome.welcome_read_users.filter(pk=self.user.pk).exists()
        )

    def test_post_deny(self):
        request = RequestFactory().post('/fake/', {})
        request.user = self.user

        response = views.WelcomeMessageView.as_view()(request, slug='f-slug-welcome')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], href('forum'))
        self.assertFalse(
            self.forum_welcome.welcome_read_users.filter(pk=self.user.pk).exists()
        )

    def test_forum_has_no_welcome_message(self):
        request = RequestFactory().get('/fake/')
        request.user = self.user

        with self.assertRaises(Http404):
            views.WelcomeMessageView.as_view()(request, slug='f-slug-no-welcome')

        self.assertFalse(
            self.forum_no_welcome.welcome_read_users.filter(pk=self.user.pk).exists()
        )

    def test_welcome_without_message_returns_404(self):
        response = self.client.get(f'/forum/{self.forum_welcome.slug}/welcome/')
        self.assertEqual(response.status_code, 404)


class TestPostView(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.forum = Forum.objects.create(slug='f-slug')

        self.topic = Topic.objects.create(
            title='A test Topic', author=self.user, forum=self.forum
        )
        self.post = Post.objects.create(
            text='Post 1', author=self.user, topic=self.topic, position=0
        )

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('forum.view_forum', registered_group, self.forum)

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.force_login(user=self.user)

    def test_post(self):
        response = self.client.get(f'/post/{self.post.id}/', follow=True)

        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{self.post.id}',
        )

    def test_not_existing_post(self):
        response = self.client.get('/post/1337/', follow=True)

        self.assertEqual(response.status_code, 404)

    def test_number_queries(self):
        with self.assertNumQueries(24):
            self.client.get(f'/post/{self.post.id}/', follow=True)


class TestFirstUnreadPost(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.forum = Forum.objects.create(slug='f-slug')
        self.topic = Topic.objects.create(
            title='A test Topic', author=self.user, forum=self.forum
        )
        self.post = Post.objects.create(
            text='Post 1', author=self.user, topic=self.topic, position=0
        )

        self.registered_group = Group.objects.get(
            name=settings.INYOKA_REGISTERED_GROUP_NAME
        )
        assign_perm('forum.view_forum', self.registered_group, self.forum)

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.force_login(user=self.user)

    def test_not_existing_topic(self):
        response = self.client.get(
            '/topic/not_existing_topic_slug23/first_unread/', follow=True
        )

        self.assertEqual(response.status_code, 404)

    def test_redirect_unread_post(self):
        response = self.client.get(
            f'/topic/{self.topic.slug}/first_unread/', follow=True
        )

        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{self.post.id}',
        )

    def test_redirect_no_new_post(self):
        mark_all_forums_read(self.user)

        response = self.client.get(
            f'/topic/{self.topic.slug}/first_unread/', follow=True
        )

        self.assertRedirects(
            response, f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/'
        )

    def test_redirect_new_post(self):
        mark_all_forums_read(self.user)
        post2 = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1
        )

        response = self.client.get(
            f'/topic/{self.topic.slug}/first_unread/', follow=True
        )

        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{post2.id}',
        )

    def test_number_queries(self):
        with self.assertNumQueries(25):
            self.client.get(f'/topic/{self.topic.slug}/first_unread/', follow=True)

    def test_subforum(self):
        subforum = Forum.objects.create(name='Public forum', parent=self.forum)
        assign_perm('forum.view_forum', self.registered_group, subforum)

        topic2 = Topic.objects.create(
            title='Another Topic', author=self.user, forum=subforum
        )
        Post.objects.create(text='Post Sub', author=self.user, topic=topic2, position=0)

        mark_all_forums_read(self.user)

        Post.objects.create(
            text='Post Sub2', author=self.user, topic=topic2, position=1
        )

        self.client.get(f'/topic/{self.topic.slug}/first_unread/', follow=True)

    def test_invalid_post_id_in_readstatus(self):
        self.user._readstatus.data = {self.forum.id: (9422976, {9470994})}
        self.user.forum_read_status = self.user._readstatus.serialize()
        self.user.save(update_fields=('forum_read_status',))

        response = self.client.get(
            f'/topic/{self.topic.slug}/first_unread/', follow=True
        )
        self.assertRedirects(
            response, f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/'
        )

    def test_topic_partly_read(self):
        post1 = Post.objects.create(topic=self.topic, author=self.user, position=1)
        post2 = Post.objects.create(topic=self.topic, author=self.user, position=2)
        Post.objects.create(topic=self.topic, author=self.user, position=3)

        self.user._readstatus.data = {self.forum.id: [None, {post1.id}]}
        self.user.forum_read_status = self.user._readstatus.serialize()
        self.user.save(update_fields=('forum_read_status',))

        response = self.client.get(
            f'/topic/{self.topic.slug}/first_unread/', follow=True
        )
        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{post2.id}',
        )


class TestLastPost(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.forum = Forum.objects.create(slug='f-slug')

        self.topic = Topic.objects.create(
            title='A test Topic', author=self.user, forum=self.forum
        )
        self.post = Post.objects.create(
            text='Post 1', author=self.user, topic=self.topic, position=0
        )

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('forum.view_forum', registered_group, self.forum)

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.force_login(user=self.user)

    def test_last_post(self):
        response = self.client.get(f'/topic/{self.topic.slug}/last_post/', follow=True)

        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{self.post.id}',
        )

    def test_last_post__two_posts(self):
        post2 = Post.objects.create(
            text='Post 2', author=self.user, topic=self.topic, position=1
        )
        response = self.client.get(f'/topic/{self.topic.slug}/last_post/', follow=True)

        self.assertRedirects(
            response,
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/a-test-topic/#post-{post2.id}',
        )

    def test_not_existing_topic(self):
        response = self.client.get(
            '/topic/not_existing_topic_slug23/last_post/', follow=True
        )

        self.assertEqual(response.status_code, 404)

    def test_number_queries(self):
        with self.assertNumQueries(24):
            self.client.get(f'/topic/{self.topic.slug}/last_post/', follow=True)


class TestMarkRead(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.public_category = Forum.objects.create(name='Public category')
        self.public_forum = Forum.objects.create(
            name='Public forum', parent=self.public_category
        )

        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('forum.view_forum', registered_group, self.public_category)
        assign_perm('forum.view_forum', registered_group, self.public_forum)

        topic = Topic.objects.create(
            title='A test Topic', author=self.user, forum=self.public_forum
        )
        Post.objects.create(text='Post 1', author=self.user, topic=topic, position=0)

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_anonymous(self):
        url = self.public_forum.get_absolute_url('markread')
        response = self.client.get(url, follow=True)

        self.assertRedirects(response, href('forum'))
        self.assertContains(response, 'Please login to mark posts as read.')

    def test_mark_all_as_read(self):
        self.client.force_login(user=self.user)

        url = href('forum', 'markread')
        response = self.client.get(url, follow=True)

        self.assertRedirects(response, href('forum'))
        self.assertContains(response, 'All forums were marked as read.')

    def test_mark_one_forum(self):
        self.client.force_login(user=self.user)

        url = self.public_forum.get_absolute_url('markread')
        response = self.client.get(url, follow=True)

        self.assertRedirects(response, url_for(self.public_forum))
        self.assertContains(
            response, f'The forum “{self.public_forum.name}” was marked as read.'
        )

    def test_no_existing_forum(self):
        self.client.force_login(user=self.user)

        url = href('forum', 'forum', 'does_not_exist', 'markread')
        response = self.client.get(url, follow=True)

        self.assertEqual(response.status_code, 404)


@freeze_time('2023-12-09T23:55:04Z')
class TestPostFeed(TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()

        self.now = timezone.now()

        self.user = User.objects.register_user('user', 'user', 'user', False)

        self.forum = Forum.objects.create(name='forum')

        self.anonymous_group = Group.objects.get(
            name=settings.INYOKA_ANONYMOUS_GROUP_NAME
        )
        assign_perm('forum.view_forum', self.anonymous_group, self.forum)
        self.topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='test topic'
        )
        Post.objects.create(
            author=self.user, topic=self.topic, text='some text', pub_date=self.now
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_no_allowed_forum(self):
        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        remove_perm('forum.view_forum', anonymous_group, self.forum)

        response = self.client.get('/feeds/short/10/', follow=True)
        self.assertEqual(response.status_code, 403)

    def test_modes(self):
        response = self.client.get('/feeds/short/10/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/feeds/title/20/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/feeds/full/50/')
        self.assertEqual(response.status_code, 200)

    def test_queries(self):
        with self.assertNumQueries(9):
            self.client.get('/feeds/full/50/')

    def test_topic_hidden(self):
        """Hide the only topic, so the feed should not contain any topics"""
        self.topic.hidden = True
        self.topic.save()

        response = self.client.get('/feeds/full/10/')
        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 0)

    def test_multiple_topics(self):
        topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='another topic'
        )
        Post.objects.create(
            author=self.user, topic=topic, text='another text', pub_date=self.now
        )

        response = self.client.get('/feeds/full/10/')
        self.assertIn(self.topic.title, response.content.decode())

        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 2)

    def test_categories(self):
        child_forum = Forum.objects.create(parent=self.forum, name='child')
        self.topic.forum = child_forum

        version = UbuntuVersion(
            '22.04', 'Jammy Jellyfish', lts=True, active=True, current=True
        )
        storage['distri_versions'] = f'[{version.as_json()}]'

        self.topic.ubuntu_version = get_version_choices()[1][0]
        self.topic.ubuntu_distro = get_distro_choices()[2][0]
        self.topic.save()

        assign_perm('forum.view_forum', self.anonymous_group, child_forum)

        response = self.client.get('/feeds/full/10/')
        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 1)

        terms = [t['term'] for t in feed.entries[0]['tags']]
        self.assertSequenceEqual(
            terms,
            [
                'child',
                'forum',
                '22.04 (Jammy Jellyfish)',
                'Edubuntu 22.04 (Jammy Jellyfish)',
            ],
        )

    def test_categories_without_version_info(self):
        with patch.object(Topic, 'get_version_info', return_value=None):
            categories = views.ForumAtomFeed().item_categories(self.topic)

        self.assertEqual(categories, [self.forum.name])

    def test_content_exact(self):
        response = self.client.get('/feeds/full/10/')

        self.maxDiff = None
        self.assertXMLEqual(
            response.content.decode(),
            """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en-us">
  <title>ubuntuusers.local:8080 forum</title>
  <link href="http://forum.ubuntuusers.local:8080/" rel="alternate" />
  <link href="http://forum.ubuntuusers.local:8080/feeds/full/10/" rel="self" />
  <id>http://forum.ubuntuusers.local:8080/</id>
  <updated>2023-12-10T00:55:04+01:00</updated>
  <subtitle>Feed contains new topics of the whole forum</subtitle>
  <rights>http://ubuntuusers.local:8080/lizenz/</rights>
  <entry>
    <title>test topic</title>
    <link href="http://forum.ubuntuusers.local:8080/topic/test-topic/" rel="alternate"/>
    <published>2023-12-10T00:55:04+01:00</published>
    <updated>2023-12-10T00:55:04+01:00</updated>
    <author>
      <name>user</name>
      <uri>http://ubuntuusers.local:8080/user/user/</uri>
    </author>
    <id>http://forum.ubuntuusers.local:8080/topic/test-topic/</id>
    <summary type="html">&lt;p&gt;some text&lt;/p&gt;</summary>
    <category term="forum"/>
    <category term="Not specified"/>
  </entry>
</feed>
""",
        )


@freeze_time('2023-12-09T23:55:04Z')
class TestPostForumFeed(TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()

        self.now = timezone.now()

        self.user = User.objects.register_user('user', 'user', 'user', False)

        self.forum = Forum.objects.create(name='hardware')

        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        assign_perm('forum.view_forum', anonymous_group, self.forum)
        self.topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='test topic'
        )
        Post.objects.create(
            author=self.user, topic=self.topic, text='some text', pub_date=self.now
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_not_allowed_forum(self):
        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        remove_perm('forum.view_forum', anonymous_group, self.forum)

        response = self.client.get(
            f'/feeds/forum/{self.forum.name}/short/10/', follow=True
        )
        self.assertEqual(response.status_code, 403)

    def test_modes(self):
        response = self.client.get(f'/feeds/forum/{self.forum.name}/short/10/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(f'/feeds/forum/{self.forum.name}/title/20/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(f'/feeds/forum/{self.forum.name}/full/50/')
        self.assertEqual(response.status_code, 200)

    def test_queries(self):
        with self.assertNumQueries(9):
            self.client.get(f'/feeds/forum/{self.forum.name}/full/50/')

    def test_child_forum(self):
        child_forum = Forum.objects.create(name='sub hardware', parent=self.forum)
        self.assertEqual(len(self.forum.children), 1)

        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        assign_perm('forum.view_forum', anonymous_group, child_forum)
        topic = Topic.objects.create(
            forum=child_forum, author=self.user, title='test topic'
        )
        post = Post.objects.create(
            author=self.user, topic=topic, text='foo text', pub_date=self.now
        )

        response = self.client.get(f'/feeds/forum/{self.forum.name}/full/50/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(post.text, response.content.decode())

    def test_topic_hidden(self):
        """Hide the only topic, so the feed should not contain any topics"""
        self.topic.hidden = True
        self.topic.save()

        response = self.client.get(f'/feeds/forum/{self.forum.name}/full/10/')
        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 0)

    def test_invalid_forum_slug(self):
        response = self.client.get('/feeds/forum/fooBarBAZ/short/10/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_multiple_topics(self):
        topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='another topic'
        )
        Post.objects.create(
            author=self.user, topic=topic, text='another text', pub_date=self.now
        )

        response = self.client.get(f'/feeds/forum/{self.forum.name}/full/10/')
        self.assertIn(self.topic.title, response.content.decode())

        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 2)

    def test_content_exact(self):
        response = self.client.get(f'/feeds/forum/{self.forum.name}/full/10/')

        self.maxDiff = None
        self.assertXMLEqual(
            response.content.decode(),
            """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en-us">
  <title>ubuntuusers.local:8080 forum – “hardware”</title>
  <link href="http://forum.ubuntuusers.local:8080/category/hardware/" rel="alternate" />
  <link href="http://forum.ubuntuusers.local:8080/feeds/forum/hardware/full/10/" rel="self" />
  <id>http://forum.ubuntuusers.local:8080/category/hardware/</id>
  <updated>2023-12-10T00:55:04+01:00</updated>
  <subtitle>Feed contains new topics of the forum “hardware”.</subtitle>
  <rights>http://ubuntuusers.local:8080/lizenz/</rights>
  <entry>
    <title>test topic</title>
    <link href="http://forum.ubuntuusers.local:8080/topic/test-topic/" rel="alternate"/>
    <published>2023-12-10T00:55:04+01:00</published>
    <updated>2023-12-10T00:55:04+01:00</updated>
    <author>
      <name>user</name>
      <uri>http://ubuntuusers.local:8080/user/user/</uri>
    </author>
    <id>http://forum.ubuntuusers.local:8080/topic/test-topic/</id>
    <summary type="html">&lt;p&gt;some text&lt;/p&gt;</summary>
    <category term="hardware"/>
    <category term="Not specified"/>
  </entry>
</feed>
""",
        )


class TestTopicFeedPostRevision(TestCase):
    """
    Test feed with a post that has two revisions.

    Only freeze setUp to a date in history, as the PostRevisions hardcodes utcnow.
    """

    client_class = InyokaClient

    @freeze_time('2023-12-09T23:55:04Z')
    def setUp(self):
        super().setUp()

        now = timezone.now().replace(microsecond=0)

        self.user = User.objects.register_user('user', 'user', 'user', False)
        self.forum = Forum.objects.create(name='hardware')

        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        assign_perm('forum.view_forum', anonymous_group, self.forum)
        self.topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='test topic'
        )
        self.post = Post.objects.create(
            author=self.user, topic=self.topic, text='some text', pub_date=now
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_post_multiple_revision_update_date(self):
        self.post.edit(text='foo')
        now = timezone.now().replace(microsecond=0)

        response = self.client.get(
            f'/feeds/topic/{self.topic.slug}/short/10/', follow=True
        )
        feed = feedparser.parse(response.content)

        feed_updated = parse_datetime(feed.entries[0].updated).replace(microsecond=0)
        self.assertEqual(feed_updated, now)


@freeze_time('2023-12-09T23:55:04Z')
class TestTopicFeed(TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()

        self.now = timezone.now()

        self.user = User.objects.register_user('user', 'user', 'user', False)

        self.forum = Forum.objects.create(name='hardware')

        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        assign_perm('forum.view_forum', anonymous_group, self.forum)
        self.topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='test topic'
        )
        Post.objects.create(
            author=self.user,
            topic=self.topic,
            text='some text',
            pub_date=self.now,
            id=1,
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_modes(self):
        response = self.client.get(f'/feeds/topic/{self.topic.slug}/short/10/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(f'/feeds/topic/{self.topic.slug}/title/20/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')
        self.assertEqual(response.status_code, 200)

    def test_queries(self):
        with self.assertNumQueries(9):
            self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')

    def test_multiple_posts(self):
        Post.objects.create(
            author=self.user, topic=self.topic, text='another text', pub_date=self.now
        )

        response = self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')
        self.assertIn(self.topic.title, response.content.decode())

        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 2)

    def test_post_with_control_characters(self):
        Post.objects.create(
            author=self.user,
            topic=self.topic,
            text='control characters \x08 \x0f in text',
            pub_date=self.now,
        )

        response = self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')
        self.assertIn(self.topic.title, response.content.decode())

    def test_topic_hidden(self):
        topic = Topic.objects.create(
            forum=self.forum, author=self.user, title='hidden topic', hidden=True
        )

        response = self.client.get(f'/feeds/topic/{topic.slug}/short/10/')
        self.assertEqual(response.status_code, 404)

    def test_post_hidden(self):
        """Create a second *hidden* post, so the feed should still only contain one post"""
        post = Post.objects.create(
            hidden=True,
            author=self.user,
            topic=self.topic,
            text='hidden text',
            pub_date=self.now,
        )

        response = self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')
        self.assertNotIn(post.text, response.content.decode())

        feed = feedparser.parse(response.content)
        self.assertEqual(len(feed.entries), 1)

    def test_forum_no_permission(self):
        forum = Forum.objects.create(name='forum no perm')
        topic = Topic.objects.create(
            forum=forum, author=self.user, title='no perm topic'
        )

        response = self.client.get(f'/feeds/topic/{topic.slug}/short/10/', follow=True)
        self.assertEqual(response.status_code, 403)

    def test_submitted_post_with_control_characters(self):
        """
        Test that control characters
          - get stripped from a post and
          - don't raise an exception upon visiting a feed
        """
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        for privilege in (
            'forum.view_forum',
            'forum.add_topic_forum',
            'forum.add_reply_forum',
        ):
            assign_perm(privilege, registered_group, self.forum)

        self.client.login(username='user', password='user')
        postdata = {'text': 'control characters \x08 \x0f in text', 'send': True}
        self.client.post(f'/topic/{self.topic.slug}/reply/', postdata)

        self.topic.refresh_from_db()
        # \x08 and x0f should be stripped from the text
        self.assertEqual(self.topic.last_post.text, 'control characters   in text')

        self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')
        self.assertEqual(int(self.topic.post_count()), 2)

    def test_topic_title_control_characters(self):
        """
        Test that control characters
          - get stripped from a topic title and
          - don't raise an exception upon visiting a feed
        """
        self.subforum = Forum.objects.create(name='sub', parent=self.forum)

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        for privilege in (
            'forum.view_forum',
            'forum.add_topic_forum',
            'forum.add_reply_forum',
        ):
            assign_perm(privilege, registered_group, self.forum)
            assign_perm(privilege, registered_group, self.subforum)

        anonymous_group = Group.objects.get(name=settings.INYOKA_ANONYMOUS_GROUP_NAME)
        assign_perm('forum.view_forum', anonymous_group, self.subforum)

        self.client.login(username='user', password='user')

        postdata = {
            'title': 'control characters \x08 \x0f',
            'ubuntu_distro': constants.get_distro_choices()[2][0],
            'text': 'newpost text',
            'send': True,
        }
        self.client.post('/forum/%s/newtopic/' % self.subforum.slug, postdata)

        response = self.client.get(f'/feeds/forum/{self.subforum.slug}/full/10/')
        self.assertContains(response, postdata['text'])

    def test_content_exact(self):
        response = self.client.get(f'/feeds/topic/{self.topic.slug}/full/50/')

        self.maxDiff = None
        self.assertXMLEqual(
            response.content.decode(),
            """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en-us">
  <title>ubuntuusers.local:8080 topic – “test topic”</title>
  <link href="http://forum.ubuntuusers.local:8080/topic/test-topic/" rel="alternate"/>
  <link href="http://forum.ubuntuusers.local:8080/feeds/topic/test-topic/full/50/" rel="self" />
  <id>http://forum.ubuntuusers.local:8080/topic/test-topic/</id>
  <updated>2023-12-10T00:55:04+01:00</updated>
  <subtitle>Feed contains posts of the topic “test topic”.</subtitle>
  <rights>http://ubuntuusers.local:8080/lizenz/</rights>
  <entry>
    <title>user (Dec. 10, 2023, 12:55 a.m.)</title>
    <link href="http://forum.ubuntuusers.local:8080/post/1/" rel="alternate"/>
    <published>2023-12-10T00:55:04+01:00</published>
    <updated>2023-12-10T00:55:04+01:00</updated>
    <author>
      <name>user</name>
      <uri>http://ubuntuusers.local:8080/user/user/</uri>
    </author>
    <id>http://forum.ubuntuusers.local:8080/post/1/</id>
    <summary type="html">&lt;p&gt;some text&lt;/p&gt;</summary>
  </entry>
</feed>
""",
        )


class TestPostlistView(TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.other_user = User.objects.register_user(
            'other_user', 'other@example.test', 'other', False
        )

        self.admin = User.objects.register_user(
            'admin', 'admin@example.test', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()

        # Create forum hierarchy
        self.category = Forum.objects.create(name='category1')
        self.forum = Forum.objects.create(name='forum1', parent=self.category)
        self.category2 = Forum.objects.create(name='category2')
        self.forum2 = Forum.objects.create(name='forum2', parent=self.category2)

        # Setup permissions
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)

        for privilege in ('forum.view_forum',):
            assign_perm(privilege, registered_group, self.category)
            assign_perm(privilege, registered_group, self.forum)
            assign_perm(privilege, registered_group, self.category2)
            assign_perm(privilege, registered_group, self.forum2)

        # Create topics and posts
        self.topic = Topic.objects.create(
            title='Topic1', author=self.user, forum=self.forum
        )
        self.topic_post1 = Post.objects.create(
            text='Topic1 Post 1', author=self.user, topic=self.topic, position=0
        )
        self.topic_post2 = Post.objects.create(
            text='Topic1 Post 2', author=self.user, topic=self.topic, position=1
        )

        self.topic2 = Topic.objects.create(
            title='Topic2', author=self.user, forum=self.forum2
        )
        self.topic2_post1 = Post.objects.create(
            text='Topic2 Post 1',
            author=self.user,
            topic=self.topic2,
            position=0,
        )
        self.topic2_post2 = Post.objects.create(
            text='Topic2 Post 2',
            author=self.user,
            topic=self.topic2,
            position=1,
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME

    def test_anonymous_user_denied_access(self):
        """Test that anonymous users cannot access postlist."""
        response = self.client.get(
            href('forum', 'author', self.user.username), follow=True
        )

        self.assertRedirects(
            response,
            f'http://{settings.BASE_DOMAIN_NAME}/login/?next=%2F%2Fforum.{settings.BASE_DOMAIN_NAME}%2Fauthor%2Fuser%2F',
        )

    def test_postlist_own_posts(self):
        """Test viewing all posts by logged-in user."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertContains(response, self.topic_post1.get_absolute_url())
        self.assertContains(response, self.topic2_post1.get_absolute_url())

    def test_postlist_other_user_posts(self):
        """Test viewing posts by a specific user."""
        self.client.force_login(user=self.other_user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertContains(response, self.topic_post1.get_absolute_url())
        self.assertContains(response, self.topic2_post1.get_absolute_url())

    def test_postlist_with_topic_slug(self):
        """Test viewing posts filtered by topic slug."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'topic', self.topic.slug)
        )

        self.assertContains(response, 'in topic')
        self.assertContains(response, self.topic_post1.get_absolute_url())
        self.assertNotContains(response, self.topic2_post1.get_absolute_url())

    def test_postlist_with_forum_slug(self):
        """Test viewing posts filtered by forum slug."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'forum', self.forum.slug)
        )

        self.assertContains(response, 'in forum')
        self.assertContains(response, self.topic_post1.get_absolute_url())
        self.assertNotContains(response, self.topic2_post1.get_absolute_url())

    def test_postlist_hidden_forum_exclusion(self):
        """Test that posts in hidden forums are excluded."""
        hidden_forum = Forum.objects.create(name='Hidden forum')
        hidden_topic = Topic.objects.create(
            title='Hidden Topic', author=self.user, forum=hidden_forum
        )
        hidden_post = Post.objects.create(
            text='Hidden Post', author=self.user, topic=hidden_topic, position=0
        )

        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertNotContains(response, hidden_post.get_absolute_url())

    def test_postlist_page_2(self):
        """Test postlist page 2. Thus, create many posts to force pagination"""
        topic = Topic.objects.create(
            title='Many Posts', author=self.user, forum=self.forum
        )
        for i in range(TOPICS_PER_PAGE + 5):
            Post.objects.create(
                text=f'Post {i}', author=self.user, topic=topic, position=i
            )

        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username, 2))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['pagination'].page, 2)

    def test_postlist_context_title_own_posts(self):
        """Test title when viewing own posts."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertEqual(response.status_code, 200)
        self.assertIn('Posts by', response.context['title'])
        self.assertIsNone(response.context['forum'])
        self.assertIsNone(response.context['topic'])

    def test_postlist_context_title_topic_filter(self):
        """Test title when filtered by topic."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'topic', self.topic.slug)
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('in topic', response.context['title'])
        self.assertEqual(response.context['topic'], self.topic)
        self.assertIsNone(response.context['forum'])

    def test_postlist_context_title_forum_filter(self):
        """Test title when filtered by forum."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'forum', self.forum.slug)
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('in forum', response.context['title'])
        self.assertEqual(response.context['forum'], self.forum)
        self.assertIsNone(response.context['topic'])

    def test_postlist_moderator_permissions_non_moderator(self):
        """Test can_moderate returns False for non-moderators."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertEqual(response.status_code, 200)
        can_moderate = response.context['can_moderate']
        self.assertFalse(can_moderate(self.topic_post1.topic))

    def test_postlist_moderator_permissions_admin(self):
        """Test can_moderate returns True for administrators."""
        assign_perm('forum.moderate_forum', self.admin, self.forum)
        self.client.force_login(user=self.admin)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertEqual(response.status_code, 200)
        can_moderate = response.context['can_moderate']
        self.assertTrue(can_moderate(self.topic_post1.topic))

    def test_postlist_nonexistent_topic_slug(self):
        """Test postlist with non-existent topic slug."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'topic', 'nonexistent-slug')
        )

        self.assertContains(response, 'No topics were found.')

    def test_postlist_nonexistent_forum_slug(self):
        """Test postlist with non-existent forum slug."""
        self.client.force_login(user=self.user)
        response = self.client.get(
            href('forum', 'author', self.user.username, 'forum', 'nonexistent-slug')
        )

        self.assertContains(response, 'No topics were found.')

    def test_postlist_empty_results(self):
        """Test postlist with user that has no posts."""
        no_posts_user = User.objects.register_user(
            'noposts', 'noposts@example.test', 'noposts', False
        )
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', no_posts_user.username))

        self.assertContains(response, 'No topics were found.')

    def test_postlist_case_insensitive_username(self):
        """Test that username lookup is case-insensitive."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username.upper()))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.topic_post1.get_absolute_url())

    def test_postlist_template_used(self):
        """Test that the correct template is used."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        self.assertTemplateUsed(response, 'forum/postlist.html')

    def test_postlist_ordering_by_date_desc(self):
        """Test that posts are ordered by pub_date descending."""
        self.client.force_login(user=self.user)
        response = self.client.get(href('forum', 'author', self.user.username))

        posts = response.context['posts']
        self.assertCountEqual(
            posts,
            [
                self.topic2_post2,
                self.topic2_post1,
                self.topic_post2,
                self.topic_post1,
            ],
        )

    def test_postlist_non_existent_user(self):
        response = self.client.get('/author/unknown-user/')
        self.assertEqual(response.status_code, 404)

    def test_author__filter_topic__anonymous(self):
        response = self.client.get(
            f'/author/{self.admin.username}/topic/{self.topic.slug}/'
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_author__filter_topic(self):
        self.client.force_login(user=self.admin)
        response = self.client.get(
            f'/author/{self.user.username}/topic/{self.topic.slug}/', follow=True
        )
        self.assertContains(response, url_for(self.topic))
        self.assertContains(response, self.topic.title)
        self.assertNotContains(response, url_for(self.topic2))

    def test_author__filter_forum(self):
        self.client.force_login(user=self.admin)
        response = self.client.get(
            f'/author/{self.user.username}/forum/{self.forum.slug}/'
        )
        self.assertContains(response, url_for(self.topic))
        self.assertContains(response, self.topic.title)
        self.assertNotContains(response, url_for(self.topic2))

    def test_author__filter_forum__anonymous(self):
        response = self.client.get(
            f'/author/{self.admin.username}/forum/{self.forum.slug}/'
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])


class TestLockTopic(TestCase):
    def setUp(self):
        super().setUp()

        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.other_user = User.objects.register_user(
            'other_user', 'other@example.test', 'other', False
        )
        self.admin = User.objects.register_user(
            'admin', 'admin@example.test', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()

        self.category = Forum.objects.create(name='Category')
        self.forum = Forum.objects.create(name='Forum', parent=self.category)

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('forum.view_forum', registered_group, self.category)
        assign_perm('forum.view_forum', registered_group, self.forum)

        self.topic = Topic.objects.create(
            title='Test Topic', author=self.user, forum=self.forum
        )
        self.post = Post.objects.create(
            text='Test Post', author=self.user, topic=self.topic, position=0
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.force_login(user=self.user)

    def test_get_returns_form(self):
        response = self.client.get(
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/test-not-exisitng-topic/lock/',
            follow=True,
        )

        self.assertContains(
            response,
            'form action="http://forum.ubuntuusers.local:8080/topic/test-not-exisitng-topic/lock/"',
        )

    def test_not_existing_topic(self):
        response = self.client.post(
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/test-not-exisitng-topic/lock/',
            data={'confirm': '(Un)lock'},
            follow=True,
        )

        self.assertEqual(response.status_code, 404)

    def test_lock_topic_by_admin(self):
        """Test that admin can lock a topic."""
        self.assertEqual(self.topic.locked, False)
        self.client.force_login(user=self.admin)

        response = self.client.post(
            url_for(self.topic, action='lock'), {'confirm': 'send'}, follow=True
        )

        self.assertContains(response, 'The topic was locked.')
        self.assertRedirects(response, f'{url_for(self.topic)}1/')
        self.topic.refresh_from_db()
        self.assertTrue(self.topic.locked)

    def test_unlock_topic_by_admin(self):
        """Test that admin can unlock a topic."""
        self.topic.locked = True
        self.topic.save()

        self.client.force_login(user=self.admin)

        response = self.client.post(
            url_for(self.topic, action='unlock'), {'confirm': 'send'}, follow=True
        )

        self.assertContains(response, 'The topic was unlocked.')
        self.assertRedirects(response, f'{url_for(self.topic)}1/')
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.locked)

    def test_POST_lock_topic_without_permission(self):
        """Test that regular user cannot lock a topic."""
        response = self.client.post(
            url_for(self.topic, action='lock'), {'confirm': 'send'}, follow=True
        )

        self.assertEqual(response.status_code, 403)
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.locked)

    def test_GET_lock_topic_without_permission(self):
        """
        To keep the implementation simple, a form is shown to all logged-in users.
        But only those with a permission in the forum, can perform the lock action
        (see test method for POST)
        """
        response = self.client.get(url_for(self.topic, action='lock'), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<form action="http://forum.{settings.BASE_DOMAIN_NAME}/topic/test-topic/lock/" method="post">',
        )
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.locked)

    @override_settings(LOGIN_URL=f'//{settings.BASE_DOMAIN_NAME}/login/')
    def test_lock_topic_anonymous_user(self):
        """Test that anonymous user is redirected to login."""
        self.client.logout()

        response = self.client.get(url_for(self.topic, action='lock'), follow=True)

        self.assertRedirects(
            response,
            f'//{settings.BASE_DOMAIN_NAME}/login/?next=http%3A//forum.ubuntuusers.local%3A8080/topic/test-topic/lock/',
        )

    def test_lock_topic_with_page_parameter(self):
        """Test locking a topic with a page parameter in the URL."""
        self.client.force_login(user=self.admin)

        response = self.client.post(
            'http://forum.%s/topic/test-topic/3/lock/' % settings.BASE_DOMAIN_NAME,
            {'confirm': 'send'},
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(f'{url_for(self.topic)}3/', 302)])
        self.topic.refresh_from_db()
        self.assertTrue(self.topic.locked)

    def test_unlock_topic_with_page_parameter(self):
        """Test unlocking a topic with a page parameter in the URL."""
        self.topic.locked = True
        self.topic.save()

        self.client.force_login(user=self.admin)

        response = self.client.post(
            'http://forum.%s/topic/test-topic/2/unlock/' % settings.BASE_DOMAIN_NAME,
            {'confirm': 'send'},
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(f'{url_for(self.topic)}2/', 302)])
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.locked)


class TestSolveTopic(TestCase):
    def setUp(self):
        super().setUp()

        self.user = User.objects.register_user(
            'user', 'user@example.test', 'user', False
        )
        self.other_user = User.objects.register_user(
            'other_user', 'other@example.test', 'other', False
        )
        self.admin = User.objects.register_user(
            'admin', 'admin@example.test', 'admin', False
        )
        self.admin.is_superuser = True
        self.admin.save()

        self.category = Forum.objects.create(name='Category')
        self.forum = Forum.objects.create(name='Forum', parent=self.category)

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('forum.view_forum', registered_group, self.category)
        assign_perm('forum.view_forum', registered_group, self.forum)

        self.topic = Topic.objects.create(
            title='Test Topic', author=self.user, forum=self.forum
        )
        self.post = Post.objects.create(
            text='Test Post', author=self.user, topic=self.topic, position=0
        )

        self.client.defaults['HTTP_HOST'] = 'forum.%s' % settings.BASE_DOMAIN_NAME
        self.client.force_login(user=self.user)

    def test_solve_topic_by_user_without_permission(self):
        """Test that a user without permission to view forum is denied access."""
        # Create a private forum that the user has no access to
        private_forum = Forum.objects.create(name='Private Forum')
        private_topic = Topic.objects.create(
            title='Private Topic', author=self.admin, forum=private_forum
        )

        response = self.client.get(url_for(private_topic, action='solve'), follow=True)

        self.assertEqual(response.status_code, 403)
        private_topic.refresh_from_db()
        self.assertFalse(private_topic.solved)

    def test_solve_topic_success(self):
        self.assertEqual(self.topic.solved, False)

        response = self.client.get(url_for(self.topic, action='solve'), follow=True)

        self.assertContains(response, 'was marked as solved')
        self.assertRedirects(response, f'{url_for(self.topic)}1/')
        self.topic.refresh_from_db()
        self.assertTrue(self.topic.solved)

    def test_unsolve_topic_success(self):
        self.topic.solved = True
        self.topic.save()

        response = self.client.get(url_for(self.topic, action='unsolve'), follow=True)

        self.assertContains(response, 'was marked as unsolved')
        self.assertRedirects(response, f'{url_for(self.topic)}1/')
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.solved)

    def test_solve_topic_with_page_parameter(self):
        """
        Test solving a topic with a page parameter in the URL.

        The redirect URL still includes the page parameter when provided
        (even if the topic has not so many pages).
        """

        response = self.client.get(
            'http://forum.{settings.BASE_DOMAIN_NAME}/topic/test-topic/3/solve/',
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(f'{url_for(self.topic)}3/', 302)])

        self.topic.refresh_from_db()
        self.assertTrue(self.topic.solved)

    def test_locked_topic__permission_denied(self):
        self.topic.locked = True
        self.topic.save()

        response = self.client.get(url_for(self.topic, action='solve'), follow=True)

        self.assertEqual(response.status_code, 403)

    def test_solve_locked_topic_by_admin(self):
        self.topic.locked = True
        self.topic.save()

        self.client.force_login(user=self.admin)

        response = self.client.get(url_for(self.topic, action='solve'), follow=True)

        self.assertRedirects(response, f'{url_for(self.topic)}1/')
        self.topic.refresh_from_db()
        self.assertTrue(self.topic.solved)

    def test_solve_topic_hidden_topic(self):
        self.topic.hidden = True
        self.topic.save()

        response = self.client.get(url_for(self.topic, action='solve'), follow=True)

        self.assertEqual(response.status_code, 403)
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.solved)
        self.assertTrue(self.topic.hidden)

    @override_settings(LOGIN_URL=f'//{settings.BASE_DOMAIN_NAME}/login/')
    def test_solve_topic__anonymous_user__no_permission(self):
        self.client.logout()

        response = self.client.get(url_for(self.topic, action='solve'), follow=True)

        self.assertRedirects(
            response,
            f'//{settings.BASE_DOMAIN_NAME}/login/?next=http%3A//forum.ubuntuusers.local%3A8080/topic/test-topic/solve/',
        )

    def test_not_existing_topic(self):
        response = self.client.get(
            f'http://forum.{settings.BASE_DOMAIN_NAME}/topic/test-not-exisitng-topic/solve/',
            follow=True,
        )
        self.assertEqual(response.status_code, 404)


class TestSubscribeForum(ForumViewTestCase):
    def test_create_subscriptions(self):
        response = self.client.get(f'/forum/{self.forum.slug}/subscribe/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Subscription.objects.user_subscribed(self.admin, self.forum))

    def test_next_redirection(self):
        next_url = url_for(self.forum)
        response = self.client.get(
            f'/forum/{self.forum.slug}/subscribe/?next={next_url}'
        )
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_create_subscription_twice(self):
        self.client.get(f'/forum/{self.forum.slug}/subscribe/')
        self.client.get(f'/forum/{self.forum.slug}/subscribe/')

        self.assertTrue(Subscription.objects.user_subscribed(self.admin, self.forum))

    def test_missing_forum(self):
        response = self.client.get('/forum/no-longer-here/subscribe/')
        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)

    def test_forum_without_view_permission_is_denied(self):
        self.client.force_login(self.user)
        response = self.client.get(f'/forum/{self.forum.slug}/subscribe/')
        self.assertEqual(response.status_code, 403)


class TestUnsubscribeForum(ForumViewTestCase):
    def test_unsubscribe(self):
        subscription = Subscription.objects.create(
            user=self.admin, content_object=self.forum
        )
        response = self.client.get(f'/forum/{self.forum.slug}/unsubscribe/')
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_unsubscribe_not_existing_subscription(self):
        response = self.client.get(f'/forum/{self.forum.slug}/unsubscribe/')
        self.assertRedirects(
            response, url_for(self.forum), fetch_redirect_response=False
        )

    def test_next(self):
        next_url = url_for(self.forum)
        response = self.client.get(
            f'/forum/{self.forum.slug}/unsubscribe/?next={next_url}'
        )
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_unsubscribe_not_existing_forum(self):
        response = self.client.get('/forum/no-longer-here/unsubscribe/')
        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)


class TestSubscribeTopic(ForumViewTestCase):
    def test_create_subscriptions(self):
        response = self.client.get(f'/topic/{self.topic.slug}/subscribe')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Subscription.objects.user_subscribed(self.admin, self.topic))

    def test_next_url(self):
        next_url = url_for(self.topic)
        response = self.client.get(
            f'/topic/{self.topic.slug}/subscribe?next={next_url}'
        )
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_not_existing_topic(self):
        response = self.client.get('/topic/no-longer-here/subscribe')
        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)

    def test_topic_without_view_permission_is_denied(self):
        self.client.force_login(self.user)
        response = self.client.get(f'/topic/{self.topic.slug}/subscribe')
        self.assertEqual(response.status_code, 403)


class TestUnsubscribeTopic(ForumViewTestCase):
    def test_remove_existing_and_missing_subscriptions(self):
        subscription = Subscription.objects.create(
            user=self.admin, content_object=self.topic
        )
        response = self.client.get(f'/topic/{self.topic.slug}/unsubscribe')
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_remove_missing_subscriptions(self):
        self.assertFalse(Subscription.objects.exists())

        response = self.client.get(f'/topic/{self.topic.slug}/unsubscribe')
        self.assertRedirects(
            response,
            href('forum', 'topic', 'test-topic'),
            fetch_redirect_response=False,
        )

    def test_next_url(self):
        next_url = href('ikhaya')
        response = self.client.get(
            f'/topic/{self.topic.slug}/unsubscribe?next={next_url}'
        )
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_next_url__external(self):
        response = self.client.get(
            f'/topic/{self.topic.slug}/unsubscribe?next=https://example.com/'
        )
        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )

    def test_not_existing_topic(self):
        response = self.client.get('/topic/no-longer-here/unsubscribe')
        self.assertRedirects(response, href('forum'), fetch_redirect_response=False)

    def test_anonymous(self):
        self.client.logout()

        response = self.client.get(f'/topic/{self.topic.slug}/unsubscribe')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])


class TestRevisionsView(ForumViewTestCase):
    def test_revision_list(self):
        revision = PostRevision.objects.create(post=self.post, text='Old text')

        response = self.client.get(f'/post/{self.post.pk}/revisions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['revisions']), [revision])

    def test_queries_needed(self):
        PostRevision.objects.create(post=self.post, text='Old text')
        PostRevision.objects.create(post=self.post, text='Old2 text')

        with self.assertNumQueries(12):
            response = self.client.get(f'/post/{self.post.pk}/revisions/')

        self.assertEqual(response.status_code, 200)

    def test_non_moderator_redirect(self):
        self.client.force_login(self.user)

        response = self.client.get(f'/post/{self.post.pk}/revisions/')

        self.assertRedirects(
            response,
            self.post.get_absolute_url(),
            fetch_redirect_response=False,
        )


class TestRestoreRevisionView(ForumViewTestCase):
    def test_restore_revision(self):
        revision = PostRevision.objects.create(post=self.post, text='Old text')
        PostRevision.objects.create(post=self.post, text='Other text')

        response = self.client.post(revision.get_absolute_url(), {'confirm': 'send'})

        self.assertEqual(response.status_code, 302)
        self.post.refresh_from_db()
        self.assertEqual(self.post.text, 'Old text')
        self.assertTrue(self.post.revisions.filter(pk=revision.pk).exists())

    def test_permission_denied(self):
        revision = PostRevision.objects.create(post=self.post, text='Old text')
        self.client.force_login(self.user)

        response = self.client.post(revision.get_absolute_url(), {'confirm': 'send'})

        self.assertEqual(response.status_code, 403)


class TestRestoreTopicView(ForumViewTestCase):
    def test_permission_denied(self):
        self.topic.hidden = True
        self.topic.save()

        self.client.force_login(self.user)
        response = self.client.post(
            f'/topic/{self.topic.slug}/restore/', {'confirm': 'send'}
        )

        self.assertEqual(response.status_code, 403)

    def test_restore(self):
        self.topic.hidden = True
        self.topic.save()

        self.client.force_login(self.admin)

        response = self.client.post(
            f'/topic/{self.topic.slug}/restore/', {'confirm': 'send'}
        )

        self.assertRedirects(
            response,
            self.topic.get_absolute_url(),
            fetch_redirect_response=False,
        )
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.hidden)


class TestDeleteTopicView(ForumViewTestCase):
    def test_get(self):
        response = self.client.get(f'/topic/{self.topic.slug}/hide/')
        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )

    def test_cancel(self):
        response = self.client.post(
            f'/topic/{self.topic.slug}/hide/', {'cancel': 'yes'}
        )
        self.assertEqual(response.status_code, 302)
        self.topic.refresh_from_db()
        self.assertFalse(self.topic.hidden)

    def test_hide_and_delete_topic(self):
        response = self.client.post(
            f'/topic/{self.topic.slug}/hide/', {'confirm': 'yes'}
        )
        self.assertEqual(response.status_code, 302)
        self.topic.refresh_from_db()
        self.assertTrue(self.topic.hidden)

        response = self.client.post(
            f'/topic/{self.topic.slug}/delete/', {'reason': 'duplicate'}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Topic.objects.filter(pk=self.topic.pk).exists())

    def test_requires_moderation_permission(self):
        self.client.force_login(self.user)
        assign_perm('forum.moderate_forum', self.user, self.forum)

        response = self.client.post(
            f'/topic/{self.topic.slug}/delete/', {'reason': 'duplicate'}
        )

        self.assertEqual(response.status_code, 403)

    def test_requires_hidden_topic(self):
        response = self.client.post(
            f'/topic/{self.topic.slug}/delete/', {'reason': 'duplicate'}
        )

        self.assertEqual(response.status_code, 403)

    @patch('inyoka.forum.views.send_deletion_notification')
    def test_delete_hidden_topic_sends_notification(self, send_notification):
        self.topic.hidden = True
        self.topic.save()

        response = self.client.post(
            f'/topic/{self.topic.slug}/delete/', {'reason': 'spam'}
        )

        self.assertEqual(response.status_code, 302)
        send_notification.assert_called_once()

    def test_non_moderator_cannot_hide_topic(self):
        self.client.force_login(self.user)

        response = self.client.post(f'/topic/{self.topic.slug}/hide/', {})
        self.assertEqual(response.status_code, 403)


class TestDeletePostView(ForumViewTestCase):
    def test_restore_post(self):
        self.post.hidden = True
        self.post.save()

        response = self.client.post(
            f'/post/{self.post.pk}/restore/', {'confirm': 'send'}
        )

        self.assertRedirects(
            response, url_for(self.post), fetch_redirect_response=False
        )

        self.post.refresh_from_db()
        self.assertFalse(self.post.hidden)

    def test_restore_post_permission_denied(self):
        self.post.hidden = True
        self.post.save()
        self.client.force_login(self.user)

        response = self.client.post(
            f'/post/{self.post.pk}/restore/', {'confirm': 'send'}
        )

        self.assertEqual(response.status_code, 403)

    def test_hide_and_delete_second_post(self):
        response = self.client.post(
            f'/post/{self.second_post.pk}/hide/', {'confirm': 'send'}
        )

        self.assertRedirects(
            response, url_for(self.second_post), fetch_redirect_response=False
        )
        self.second_post.refresh_from_db()
        self.assertTrue(self.second_post.hidden)

        response = self.client.post(
            f'/post/{self.second_post.pk}/delete/', {'confirm': 'send'}
        )
        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )
        self.assertFalse(Post.objects.filter(pk=self.second_post.pk).exists())

    def test_first_post_cannot_be_hidden_or_deleted(self):
        response = self.client.post(f'/post/{self.post.pk}/hide/', {'confirm': 'send'})
        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )

        response = self.client.post(
            f'/post/{self.post.pk}/delete/', {'confirm': 'send'}
        )
        self.assertEqual(response.status_code, 302)

    def test_single_post_topic_cannot_be_hidden(self):
        topic = Topic.objects.create(
            title='Single post topic', author=self.admin, forum=self.forum
        )
        post = Post.objects.create(text='Only post', author=self.admin, topic=topic)

        response = self.client.post(f'/post/{post.pk}/hide/', {'confirm': 'send'})

        self.assertRedirects(
            response,
            href('forum', 'topic', topic.slug, 'hide'),
            fetch_redirect_response=False,
        )
        self.assertTrue(Post.objects.filter(pk=post.pk).exists())

    def test_unknown_post_action_redirects_to_topic(self):
        request = RequestFactory().post('/', {'confirm': 'send'})
        request.user = self.admin

        response = views.delete_post(request, self.second_post.pk, action='unknown')

        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )

    def test_hide_post_permission_denied(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f'/post/{self.second_post.pk}/hide/', {'confirm': 'send'}
        )

        self.assertEqual(response.status_code, 403)

    def test_delete_post_permission_denied(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f'/post/{self.second_post.pk}/delete/', {'confirm': 'send'}
        )
        self.assertEqual(response.status_code, 403)


class TestNextTopicView(ForumViewTestCase):
    def test_next_topic__forum_fallback(self):
        response = self.client.get(f'/topic/{self.topic.slug}/next/')
        self.assertRedirects(
            response, url_for(self.forum), fetch_redirect_response=False
        )

    def test_next_topic(self):
        later_topic = Topic.objects.create(
            title='Later topic', author=self.admin, forum=self.forum
        )
        Post.objects.create(
            text='Later post',
            author=self.admin,
            topic=later_topic,
            position=0,
            pub_date=timezone.now(),
        )
        response = self.client.get(f'/topic/{self.topic.slug}/next/')
        self.assertRedirects(
            response, url_for(later_topic), fetch_redirect_response=False
        )

    def test_unknown_topic_returns_not_found(self):
        response = self.client.get('/topic/no-such-topic/next/')
        self.assertEqual(response.status_code, 404)


class TestPreviousTopicView(ForumViewTestCase):
    def test_previous__forum_fallback(self):
        response = self.client.get(f'/topic/{self.topic.slug}/previous/')
        self.assertRedirects(
            response, url_for(self.forum), fetch_redirect_response=False
        )

    def test_previous_topic(self):
        new_topic = Topic.objects.create(
            title='Earlier topic', author=self.admin, forum=self.forum
        )
        Post.objects.create(
            text='Earlier post',
            author=self.admin,
            topic=new_topic,
            position=0,
            pub_date=timezone.now(),
        )
        response = self.client.get(f'/topic/{new_topic.slug}/previous/')
        self.assertRedirects(
            response, url_for(self.topic), fetch_redirect_response=False
        )

    def test_unknown_topic_returns_not_found(self):
        response = self.client.get('/topic/no-such-topic/previous/')
        self.assertEqual(response.status_code, 404)


class TestForumCreateView(ForumViewTestCase):
    def test_create_forum__get(self):
        response = self.client.get('/forum/new/')
        self.assertEqual(response.status_code, 200)

    def test_create_forum__post__anonymous(self):
        self.client.logout()
        response = self.client.post('/forum/new/', {})

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_create_forum__post(self):
        response = self.client.post(
            '/forum/new/',
            {
                'name': 'New forum',
                'slug': 'new-forum',
                'parent': self.category.pk,
                'position': 0,
            },
        )

        self.assertRedirects(response, href('forum', 'forum', 'new-forum'))
        self.assertTrue(Forum.objects.filter(slug='new-forum').exists())


class TestForumUpdateView(ForumViewTestCase):
    @patch.object(Forum, 'clear_welcome')
    def test_update_forum_clears_changed_welcome(self, clear_welcome):
        self.forum.welcome_title = 'Old title'
        self.forum.welcome_text = 'Old text'
        self.forum.save()

        response = self.client.get(f'/forum/{self.forum.slug}/edit/')
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            f'/forum/{self.forum.slug}/edit/',
            {
                'name': self.forum.name,
                'slug': self.forum.slug,
                'parent': self.category.pk,
                'welcome_title': 'New title',
                'welcome_text': 'New text',
                'position': 0,
            },
        )
        self.assertEqual(response.status_code, 302)
        clear_welcome.assert_called_once()

    def test_update_without_welcome_change_does_not_clear_welcome(self):
        self.forum.welcome_title = 'Welcome'
        self.forum.welcome_text = 'Read this'
        self.forum.save()

        response = self.client.post(
            f'/forum/{self.forum.slug}/edit/',
            {
                'name': 'Changed name',
                'slug': self.forum.slug,
                'parent': self.category.pk,
                'welcome_title': self.forum.welcome_title,
                'welcome_text': self.forum.welcome_text,
                'position': 0,
            },
        )
        self.assertEqual(response.status_code, 302)

        self.forum.refresh_from_db()
        self.assertEqual(self.forum.name, 'Changed name')
