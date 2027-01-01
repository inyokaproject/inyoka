"""
    tests.apps.portal.test_views
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Test portal views.

    :copyright: (c) 2012-2027 by the Inyoka Team, see AUTHORS for more details.
    :license: BSD, see LICENSE for more details.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.http import Http404
from django.test import Client, RequestFactory
from django.test.utils import override_settings
from django.utils import timezone as dj_timezone
from django.utils import translation
from django.utils.translation import gettext as _
from freezegun import freeze_time
from guardian.shortcuts import assign_perm

from inyoka.forum.models import Forum, Post, Topic
from inyoka.ikhaya.models import Article, Category, Event
from inyoka.portal.models import (
    PRIVMSG_FOLDERS,
    Linkmap,
    PrivateMessage,
    PrivateMessageEntry,
    StaticPage,
    Subscription,
    Ticket,
    TicketReason,
)
from inyoka.portal.user import Group, User
from inyoka.portal.views import static_page
from inyoka.utils.forms import CaptchaField
from inyoka.utils.test import InyokaClient, TestCase
from inyoka.utils.urls import href
from inyoka.utils.user import gen_activation_key


class TestViews(TestCase):

    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.admin = User.objects.register_user('admin', 'admin', 'admin', False)
        self.admin.is_superuser = True
        self.admin.save()

        self.client.defaults['HTTP_HOST'] = settings.BASE_DOMAIN_NAME
        self.client.login(username='admin', password='admin')

    def test_group_get_not_existing(self):
        response = self.client.get('/group/Lorem_not_existing/edit/', follow=True)
        self.assertContains(response, 'The group “Lorem_not_existing” does not exist')

    def test_group_new_get(self):
        response = self.client.get('/group/new/')
        self.assertEqual(response.status_code, 200)

    def test_group(self):
        """Test the creation of groups and if they handle invalid groupnames
        correctly.
        """

        postdata = {'name': 'Lorem'}
        with translation.override('en-us'):
            response = self.client.post('/group/new/', postdata)
            self.assertEqual(response.status_code, 302)

        postdata = {'name': 'LOr3m'}
        with translation.override('en-us'):
            response = self.client.post('/group/Lorem/edit/', postdata, follow=True)
            self.assertNotContains(
                response,
                'The group name contains invalid chars',
            )

        postdata = {'name': '£Ø®€m'}
        with translation.override('en-us'):
            response = self.client.post('/group/LOr3m/edit/', postdata)
            self.assertContains(
                response,
                'The group name contains invalid chars',
            )

    def test_linkmap__without_permission(self):
        """Test if the link map throws 403 without permission"""
        self.client.login(username='user', password='user')
        response = self.client.get('/linkmap/')
        self.assertEqual(response.status_code, 403)

    def test_linkmap__with_permission(self):
        """Test if the link map site is reachable"""
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_linkmap', registered_group)

        self.client.login(username='user', password='user')
        response = self.client.get('/linkmap/')
        self.assertEqual(response.status_code, 200)

    def test_linkmap__post_valid(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_linkmap', registered_group)
        self.client.login(username='user', password='user')

        data = {
            'form-TOTAL_FORMS': '3',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',

            'form-0-token': 'uu',
            'form-0-url': 'https://uu.test/',
            'form-0-icon': '',
        }
        response = self.client.post('/linkmap/', data=data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Linkmap.objects.count(), 1)

        css_name = Linkmap.objects.get_css_basename()
        self.assertIsNotNone(css_name)

    def test_linkmap__post_invalid(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_linkmap', registered_group)
        self.client.login(username='user', password='user')

        data = {
            'form-TOTAL_FORMS': '3',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',

            'form-0-token': 'uu',
            'form-0-url': 'apt://uu.test/',  # invalid protocol
            'form-0-icon': '',
        }
        response = self.client.post('/linkmap/', data=data)
        self.assertIn(b'Enter a valid URL.', response.content)

    def test_linkmap_export(self):
        Linkmap.objects.create(token='uu', url='https://uu.test/')

        response = self.client.get('/linkmap/export/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'uu,https://uu.test/\r\n')

    def test_subscribe_user(self):
        """Test if it is possible to subscribe to users."""
        with translation.override('en-us'):
            response = self.client.post('/user/user/subscribe/', follow=True)
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/user/user/')
        self.assertIn(
            'You will now be notified about activities of “user”.',
            response.content.decode('utf-8'),
        )
        self.assertTrue(Subscription.objects.user_subscribed(self.admin, self.user))

    def test_subscribe_user_as_unauthorized(self):
        """Make sure that unauthorized users can’t subscribe to other users"""
        with translation.override('en-us'):
            self.client.login(username='user', password='user')
            response = self.client.post('/user/admin/subscribe/')
            self.assertEqual(response.status_code, 403)
        self.assertFalse(Subscription.objects.user_subscribed(self.user, self.admin))

    def test_unsubscribe_user(self):
        """Test if it is possible to unsubscribe from users."""
        Subscription(user=self.admin, content_object=self.user).save()
        with translation.override('en-us'):
            response = self.client.post('/user/user/unsubscribe/', follow=True)
        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/user/user/')
        self.assertContains(
            response,
            'From now on you won’t be notified anymore about activities of “user”.'
        )
        self.assertFalse(Subscription.objects.user_subscribed(self.admin, self.user))

    def test_unsubscribe_user__get_request(self):
        Subscription(user=self.admin, content_object=self.user).save()
        with translation.override('en-us'):
            response = self.client.get('/user/user/unsubscribe/', follow=True)

        self.assertContains(
            response,
            'Do you want to unsubscribe from the user'
        )

    def test_ikhaya_redirect(self):
        category = Category.objects.create(name="Categrory")
        a = Article.objects.create(author=self.admin, subject="Subject",
                                   text="Text",
                                   publication_datetime=datetime(2024, 10, 10, 9, 30, 0, tzinfo=timezone.utc),
                                   category=category)

        response = self.client.get(f'/ikhaya/{a.id}/')

        self.assertRedirects(response,
                             f'http://ikhaya.{settings.BASE_DOMAIN_NAME}/2024/10/10/subject/',
                             fetch_redirect_response=False)


    def test_csrf_failure(self):
        csrf_client = Client(enforce_csrf_checks=True)

        self.page = StaticPage.objects.create(key='foo', title='foo')

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = csrf_client.post(href('portal', 'page', 'new'),
                         {'send': 'Send', 'title': 'con',
                               'content': 'My content'})

        self.assertContains(response, 'CSRF verification failed. Request aborted.', status_code=403)

    def test_about_inyoka(self):
        response = self.client.get('/inyoka/')
        self.assertContains(response, 'Inyoka', status_code=200)

    def test_invalid_post_as_anonymous(self):
        self.client.logout()
        response = self.client.post('/',
                                    data={},
                                    content_type="multipart/form-data;", # should include a boundary
        )
        self.assertEqual(response.status_code, 400)


class TestAuthViews(TestCase):

    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)

    def test_valid_login(self):
        """Test the login with valid credentials."""
        postdata = {'username': 'user', 'password': 'user'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata, follow=True)
            self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')
            self.assertInHTML('<div class="message success">%s</div>'
                              % _('You have successfully logged in.'),
                              response.content.decode(), count=1)

            self.assertTrue(response.client.session.get_expire_at_browser_close())

            response = self.client.get('/login/', follow=True)
            self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')
            self.assertInHTML('<div class="message error">%s</div>'
                              % _('You are already logged in.'),
                              response.content.decode(), count=1)

    def test_valid_login__email(self):
        """Test the login with valid e-mail (instead of username)."""
        postdata = {'username': self.user.email, 'password': 'user'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata, follow=True)
            self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')
            self.assertInHTML('<div class="message success">%s</div>'
                              % _('You have successfully logged in.'),
                              response.content.decode(), count=1)

            self.assertTrue(response.client.session.get_expire_at_browser_close())

    def test_login_with_permanent_flag(self):
        """Test the “stay logged in” function."""
        postdata = {'username': 'user', 'password': 'user', 'permanent': 'on'}
        response = self.client.post('/login/', postdata, follow=True)
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')

        self.assertFalse(self.client.session.get_expire_at_browser_close())
        self.assertEqual(self.client.session.get_expiry_age(),
                         settings.SESSION_COOKIE_AGE)

    def test_login_as_banned_user(self):
        """Make sure that banned users can’t login."""
        banned_user = User.objects.register_user('badboy', 'bad', 'bad', False)
        banned_user.status = User.STATUS_BANNED
        banned_user.save()

        postdata = {'username': 'badboy', 'password': 'bad'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata)
            self.assertContains(response, 'is currently banned.')

    def test_login_as_inactive_user(self):
        """Make sure inactive users can’t login.

        Users who not confirmed their account via email are inactive and should
        not be able to login.
        """
        self.user.status = User.STATUS_INACTIVE
        self.user.save()

        postdata = {'username': 'user', 'password': 'user'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata)
            self.assertContains(response, 'is inactive.')

    def test_login_invalid_password_hash(self):
        """Some users have a static string instead of a hash (as they still had unsafe password hashes). They should
         not be able to login. Instead, they should request a reset link via mail."""
        self.user.password = "was_sha1_until_2024"
        self.user.save()

        postdata = {'username': 'user', 'password': 'user'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata)
            self.assertContains(response, 'Please enter a correct Username and password.')

        # try if mail is send out for reset link
        postdata = {'email': self.user.email}
        with translation.override('en-us'):
            self.client.post('/lost_password/', postdata)
        subject = mail.outbox[0].subject
        self.assertIn('New password for “user”', subject)

    def test_login_wrong_password(self):
        """Obviously, a login should fail when a wrong password was submitted."""
        postdata = {'username': 'user', 'password': 'wrong_password'}
        with translation.override('en-us'):
            response = self.client.post('/login/', postdata)
        self.assertContains(response, 'Please enter a correct')

    def test_login_safe_redirects(self):
        """External redirects are not allowed after login.

        For convenience, users will be redirected to the page they came from
        after they logged in, but this does not include external pages. This
        test makes sure that such a redirect will fail while internal ones
        should work.
        """
        self.client.login(username='user', password='user')

        next = 'http://google.at'
        response = self.client.get('/login/', {'next': next}, follow=True)
        # We don't allow redirects to external pages!
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')

        next = 'http://%s/calendar/' % settings.BASE_DOMAIN_NAME
        response = self.client.get('/login/', {'next': next}, follow=True)
        # But internal redirects are fine.
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/calendar/')

    def test_logout_as_anonymous(self):
        """If a user is logging out without being logged in previously,
        display a message telling that the user.
        """
        with translation.override('en-us'):
            response = self.client.post('/logout/', follow=True)
            self.assertContains(response, 'You were not logged in.')

    def test_logout_requires_post(self):
        response = self.client.get('/logout/')
        self.assertEqual(response.status_code, 405)

    def test_logout(self):
        """Check if a session is properly cleaned up after a user requested a
        logout out of his account.
        """
        self.client.login(username='user', password='user')
        # Trigger a request to / to properly fill up the session.
        response = self.client.get('/')
        self.assertIn('_auth_user_id', list(self.client.session.keys()))
        self.assertIn('_auth_user_backend', list(self.client.session.keys()))

        next = 'http://%s/login/' % settings.BASE_DOMAIN_NAME
        response = self.client.post('/logout/', {'next': next})

        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/login/')
        self.assertNotIn('_auth_user_id', list(self.client.session.keys()))
        self.assertNotIn('_auth_user_backend', list(self.client.session.keys()))

    def test_logout_safe_redirects(self):
        """External redirects are not allowed after logout.

        For convenience, users will be redirected to the page they came from
        after they logged out, but this does not include external pages. This
        test makes sure that such a redirect will fail while internal ones
        should work.
        """
        next = 'http://google.at'
        response = self.client.post('/logout/', {'next': next}, follow=True)
        # We don't allow redirects to external pages!
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')

        next = 'http://%s/calendar/' % settings.BASE_DOMAIN_NAME
        response = self.client.post('/logout/', {'next': next}, follow=True)
        # But internal redirects are fine.
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/calendar/')

    def test_lost_password(self):
        """Test the “lost password” feature.

        If a user forgot his password, he can use this feature to set a new
        one. This is done by generating a unique link and sending it to the
        emailaddress of the user. Check here if this email will be generated
        properly.
        """
        postdata = {'email': 'user@example.com'}
        with translation.override('en-us'):
            response = self.client.post('/lost_password/', postdata)
        subject = mail.outbox[0].subject
        self.assertIn('New password for “user”', subject)
        body = mail.outbox[0].body
        link = re.search(r'(/lost_password/.*)\n', body).groups()[0]
        with translation.override('en-us'):
            response = self.client.get(link, follow=True)
        self.assertContains(response, 'You can set a new password')

    def test_lost_password_as_authenticated_user(self):
        """The “lost password” feature should not be available for logged in
        users.
        """
        self.client.login(username='user', password='user')
        with translation.override('en-us'):
            response = self.client.get('/lost_password/', follow=True)
        self.assertContains(response, 'You are already logged in.')

    def test_lost_password__banned_account(self):
        self.user.status = User.STATUS_BANNED
        self.user.save()

        self.client.post('/lost_password/', {'email': self.user.email})
        self.assertEqual(len(mail.outbox), 0)

    def test_lost_password__unusable_password(self):
        self.user.set_unusable_password()
        self.user.save()

        self.client.post('/lost_password/', {'email': self.user.email})
        self.assertEqual(len(mail.outbox), 0)

    def test_reactivate_user_as_authenticated_user(self):
        self.client.login(username='user', password='user')
        with translation.override('en-us'):
            response = self.client.get('/confirm/reactivate_user', follow=True)
        self.assertContains(response, 'You cannot reactivate an account while '
                            + 'you are logged in.', status_code=403)

    def test_confirm_direct_get_request(self):
        self.client.login(username='user', password='user')
        with translation.override('en-us'):
            response = self.client.get('/confirm/set_new_email/?token=ThisIsAToken')
        self.assertContains(response, 'ThisIsAToken')

    def test_user_deactivate__wrong_password(self):
        self.client.login(username='user', password='user')

        postdata = {'password_confirmation': 'wrong_password'}
        response = self.client.post('/usercp/deactivate/', postdata, follow=True)
        self.assertContains(response, 'The entered password is wrong.')

    def test_user_deactivate_and_recover(self):
        """Test the user deactivate and recover feature.
        """
        self.client.login(username='user', password='user')
        postdata = {'password_confirmation': 'user'}
        with translation.override('en-us'):
            response = self.client.post('/usercp/deactivate/', postdata, follow=True)
        self.assertContains(response, 'Your account was deactivated.')

        self.assertTrue(User.objects.get(pk=self.user.pk).is_deleted)

        # Once an account is deactivated the user session will be terminated.
        self.assertFalse(self.client.user.is_authenticated)

        subject = mail.outbox[0].subject
        self.assertIn('Deactivation of your account “user”', subject)
        code = re.search(r'(?im)^ {4}[a-z0-9_-]+?:[a-z0-9_-]+?:[a-z0-9_-]+?$',
                         mail.outbox[0].body).group(0).strip()
        postdata = {'token': code}
        with translation.override('en-us'):
            response = self.client.post('/confirm/reactivate_user/', postdata, follow=True)
        self.assertContains(response, 'The account “user” was reactivated.')
        self.assertTrue(User.objects.get(pk=self.user.pk).is_active)

    def test_user_change_mail_and_recover(self):
        self.client.login(username='user', password='user')
        postdata = {'email': 'newmail@example.com'}
        with translation.override('en-us'):
            response = self.client.post('/usercp/profile/', postdata, follow=True)
        self.assertContains(response, 'You’ve been sent an email to confirm your new email address.')

        # Changing an email address requires a valid session
        self.client.logout()
        self.assertFalse(self.client.user.is_authenticated)

        # Perform mail change with invalid token
        self.client.login(username='user', password='user')
        postdata = {'token': 'ThisIsAWrongToken'}
        with translation.override('en-us'):
            response = self.client.post('/confirm/set_new_email/', postdata, follow=True)
        self.assertContains(response, 'The entered token is invalid or has expired.')
        self.client.logout()

        # Perform invalid mail change
        subject = mail.outbox[0].subject
        self.assertIn('Confirm email address', subject)
        code = re.search(r'(?im)^ {4}[a-z0-9_-]+?:[a-z0-9_-]+?:[a-z0-9_-]+?$',
                         mail.outbox[0].body).group(0).strip()
        postdata = {'token': code}
        with translation.override('en-us'):
            response = self.client.post('/confirm/set_new_email/', postdata, follow=True)
        self.assertContains(response, 'You need to be logged in before you can continue.')

        # Perform successful email change and log the user out again
        self.client.login(username='user', password='user')
        with translation.override('en-us'):
            response = self.client.post('/confirm/set_new_email/', postdata)
        self.client.logout()
        self.assertFalse(self.client.user.is_authenticated)

        # Perform invalid mail reset
        subject = mail.outbox[1].subject
        self.assertIn('Email address changed', subject)
        code = re.search(r'(?im)^ {4}[a-z0-9_-]+?:[a-z0-9_-]+?:[a-z0-9_-]+?$',
                         mail.outbox[1].body).group(0).strip()
        postdata = {'token': code}
        with translation.override('en-us'):
            response = self.client.post('/confirm/reset_email/', postdata, follow=True)
        self.assertContains(response, 'You need to be logged in before you can continue.')

        # Perform successful email reset
        self.client.login(username='user', password='user')
        with translation.override('en-us'):
            response = self.client.post('/confirm/reset_email/', postdata, follow=True)
        self.assertContains(response, 'Your email address was reset.')


class TestRegister(TestCase):

    client_class = InyokaClient
    username = 'Emma29'

    def setUp(self):
        super().setUp()
        self.url = '/register/'
        self.client.defaults['HTTP_HOST'] = settings.BASE_DOMAIN_NAME

        logging.debug(self.client.session.session_key) # otherwise, None in CaptchaField

    def test_get_status_code(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)

    def test_get_no_cookie(self):
        session_cookie = settings.SESSION_COOKIE_NAME
        self.client.cookies[session_cookie] = ""

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 400)

    def post_username(self, form_username):
        User.objects.create(username=self.username)

        response = self.client.post(self.url, data={'username': form_username})
        return response.context['form']

    def test_username__invalid_characters(self):
        form = self.post_username(' ?')

        self.assertEqual(form.errors['username'],
                         ['Your username contains invalid characters. '
                          'Only alphanumeric chars and \u201c-\u201d are allowed.'])

    def test_username__exists_already(self):
        form = self.post_username(self.username)

        self.assertEqual(form.errors['username'],
                         ['This username is not available, please try another one.'])

    def test_username__exists_different_case(self):
        form = self.post_username(self.username.lower())

        self.assertEqual(form.errors['username'],
                         ['This username is not available, please try another one.'])

    def test_username__partly_same_exists(self):
        form = self.post_username(self.username[:-1])

        self.assertNotIn('username', form.errors)

    def test_username__prevent_email_address(self):
        form = self.post_username('foobar@inyoka.test')

        self.assertEqual(form.errors['username'],
                         ['Please do not enter an email address as username.'])

    def test_safe_redirects(self):
        """External redirects are not allowed after visiting the register page.

        For convenience, users will be redirected to the page they came from
        when they visited the register page, but this does not include external
        pages. This test makes sure that such a redirect will fail while
        internal ones should work.
        """
        User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        next = 'http://google.at'
        response = self.client.get(self.url, {'next': next}, follow=True)
        # We don't allow redirects to external pages!
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/')

        next = 'http://%s/calendar/' % settings.BASE_DOMAIN_NAME
        response = self.client.get(self.url, {'next': next}, follow=True)
        # But internal redirects are fine.
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/calendar/')

    def test_as_authenticated_user(self):
        """Logged-in users shall not be able to register a new account."""
        User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        with translation.override('en-us'):
            response = self.client.get(self.url, follow=True)
        self.assertContains(response, 'You are already logged in.')

    def test_register(self):
        """Test the process of registering a new account.

        Checks if an email is sent to activate the new account.
        """
        self.client.get(self.url) # fill cache with captcha

        captcha = cache.get(CaptchaField(self.client.session)._session_cache_key())
        postdata = {
            'username': 'apollo13',
            'password': 'secret',
            'confirm_password': 'secret',
            'email': 'apollo13@example.com',
            'terms_of_usage': '1',
            'captcha_0': captcha.solution,
            'captcha_1': ''
        }

        self.assertEqual(0, len(mail.outbox))
        with translation.override('en-us'):
            self.client.post(self.url, postdata)
        self.assertEqual(1, len(mail.outbox))
        subject = mail.outbox[0].subject
        self.assertIn('Activation of the user “apollo13”', subject)

    def test_register_deactivated(self):
        """Test the process of registering a new account.

        Checks that a disabled registration doesn't allow registering new users.
        """
        with override_settings(INYOKA_DISABLE_REGISTRATION=True):
            with translation.override('en-us'):
                response = self.client.get(self.url, follow=True)
        self.assertRedirects(response, href('portal'))
        self.assertContains(response, 'User registration is currently disabled.')

    def test_contains_captcha(self):
        """The captcha is rendered via an own `ImageCaptchaWidget`"""
        response = self.client.get(self.url)
        self.assertContains(response, '<img src="data:image/')

    def test__renew_captcha(self):
        """
        The captcha should change if the user requested so via a button.
        """
        regex = '<img src="(?P<encoded_img>data:image.*)" class'

        self.client.get(self.url) # session changes after first request, but is stable afterwards...

        response = self.client.get(self.url)
        base64_img = re.search(regex, response.content.decode(), re.MULTILINE).group('encoded_img')
        solution1 = response.context['form'].fields['captcha'].captcha.solution

        postdata = {
            'renew_captcha': '1',
        }
        response = self.client.post(self.url, postdata)
        base64_img_2 = re.search(regex, response.content.decode(), re.MULTILINE).group('encoded_img')
        solution2 = response.context['form'].fields['captcha'].captcha.solution

        with self.subTest('captcha solution differs'):
            self.assertNotEqual(solution1, solution2)
        with self.subTest('image differs'):
            self.assertNotEqual(base64_img, base64_img_2)

    def test_two_get_same_captcha_solution(self):
        """
        If the captcha was not used, display the same captcha for the same session.
        """
        self.client.get(self.url) # session changes after first request, but is stable afterwards...

        response = self.client.get(self.url)
        solution1 = response.context['form'].fields['captcha'].captcha.solution

        response = self.client.get(self.url)
        solution2 = response.context['form'].fields['captcha'].captcha.solution

        self.assertEqual(solution1, solution2)

    def test_new_captcha_after_successful_submission(self):
        """
        The same captcha should be only usable for one registration.
        After a person successfully registered, display a different captcha.
        """
        self.client.get(self.url) # session changes after first request, but is stable afterwards...

        captcha = cache.get(CaptchaField(self.client.session)._session_cache_key())
        solution1 = captcha.solution
        postdata = {
            'username': 'apollo13',
            'password': 'secret',
            'confirm_password': 'secret',
            'email': 'apollo13@example.com',
            'terms_of_usage': '1',
            'captcha_0': solution1,
            'captcha_1': ''
        }
        self.client.post(self.url, postdata)

        response = self.client.get(self.url)
        solution2 = response.context['form'].fields['captcha'].captcha.solution

        self.assertNotEqual(solution1, solution2)

    def test__wrong_captcha(self):
        postdata = {
            'captcha_0': 'foobar',
        }
        response = self.client.post(self.url, postdata)

        self.assertFormError(response.context['form'], 'captcha', errors=['The entered CAPTCHA was incorrect.'])

    def test_bot_field(self):
        """
        If the second captcha field is filled with content, display a message
        that the user was classified as a bot.
        """
        captcha = cache.get(CaptchaField(self.client.session)._session_cache_key())
        postdata = {
            'password': 'secret',
            'confirm_password': 'secret',
            'captcha_0': captcha.solution,
            'captcha_1': 'foobar',
        }
        response = self.client.post(self.url, postdata)

        self.assertFormError(response.context['form'], None, errors=[])
        self.assertFormError(response.context['form'], 'captcha', errors=['You have entered an invisible field and were therefore classified as a bot.'])

    def test__missing_captcha(self):
        postdata = {
            'password': 'secret',
            'confirm_password': 'secret',
        }
        response = self.client.post(self.url, postdata)

        self.assertFormError(response.context['form'], None, errors=[])
        self.assertFormError(response.context['form'], 'captcha', errors=['This field is required.'])


class TestPasswordChangeView(TestCase):

    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user('user', 'user@example.test', 'user', False)

        self.client.defaults['HTTP_HOST'] = settings.BASE_DOMAIN_NAME
        self.client.login(username='user', password='user')

    def test_invalid__new_password_does_not_match_confirm(self):
        data = {'old_password': 'PASS123', 'new_password1': 'PASS456',
                'new_password2': 'XYZ'}
        response = self.client.post('/usercp/password/', data=data)
        self.assertIn(
            "The two password fields didn’t match.",
            response.content.decode('utf-8'),
        )

    def test_success_url(self):
        data = {"old_password": "user", "new_password1": "new", "new_password2": "new"}
        response = self.client.post('/usercp/password/', data=data, follow=True)

        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/usercp/')
        self.assertIn(
            'Your password was changed successfully.',
            response.content.decode('utf-8'),
        )


class TestPrivMsgViews(TestCase):

    client_class = InyokaClient

    def setUp(self):
        super().setUp()
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')
        self.client.defaults['HTTP_HOST'] = settings.BASE_DOMAIN_NAME

    def test_access(self):
        response = self.client.get('/privmsg/', follow=True)
        self.assertRedirects(response, 'http://' + settings.BASE_DOMAIN_NAME + '/privmsg/inbox/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/privmsg/inbox/')
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/privmsg/does_not_exist/')
        self.assertEqual(response.status_code, 404)

        response = self.client.get('/privmsg/42/')
        self.assertEqual(response.status_code, 404)


    def test_invalid_action(self):
        pm1 = PrivateMessage.objects.create(author=self.user, subject='Subject',
                                            text='Text', pub_date=dj_timezone.now())
        PrivateMessageEntry.objects.create(message=pm1, user=self.user,
                                           read=False,
                                           folder=PRIVMSG_FOLDERS['sent'][0])

        url = f'http://{settings.BASE_DOMAIN_NAME}/privmsg/sent/{pm1.id}/?action=invalidaction'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_delete_many(self):
        user2 = User.objects.register_user('user2', 'user2@example.com', 'user', False)
        pm1 = PrivateMessage.objects.create(author=user2, subject='Subject',
            text='Text', pub_date=dj_timezone.now())
        PrivateMessageEntry.objects.create(message=pm1, user=user2,
            read=False, folder=PRIVMSG_FOLDERS['sent'][0])
        pme1 = PrivateMessageEntry.objects.create(message=pm1, user=self.user,
            read=False, folder=PRIVMSG_FOLDERS['inbox'][0])
        pm2 = PrivateMessage.objects.create(author=user2, subject='Subject',
            text='Text', pub_date=dj_timezone.now())
        PrivateMessageEntry.objects.create(message=pm2, user=user2,
            read=False, folder=PRIVMSG_FOLDERS['sent'][0])
        pme2 = PrivateMessageEntry.objects.create(message=pm2, user=self.user,
            read=False, folder=PRIVMSG_FOLDERS['inbox'][0])

        # Check location and read status of new messages
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            folder=PRIVMSG_FOLDERS['inbox'][0]).count(), 2)
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            read=False).count(), 2)

        # Delete messages in inbox
        response = self.client.post('/privmsg/inbox/', {'delete': [pme1.pk, pme2.pk]})
        self.assertEqual(response.status_code, 302)

        # Check that deleted messages are in the trash and they are marked as read
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            folder=PRIVMSG_FOLDERS['trash'][0]).count(), 2)
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            read=True).count(), 2)

        # Permanently Delete messages in trash
        response = self.client.post('/privmsg/trash/', {'delete': [pme1.pk, pme2.pk]})
        self.assertEqual(response.status_code, 302)

        # Check that messages are not in any folder
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            folder__isnull=True).count(), 2)
        self.assertEqual(PrivateMessageEntry.objects.filter(user=self.user,
            read=True).count(), 2)


class TestStaticPageView(TestCase):
    client_class = InyokaClient

    def test_returns_404_if_page_does_no_exist(self):
        request = RequestFactory().get('/')

        with self.assertRaises(Http404):
            static_page(request, 'should_no_exist')

    def test_content(self):
        page = StaticPage.objects.create(key='foo', title='foo')
        response = self.client.get(page.get_absolute_url())

        self.assertEqual(response.context['title'], page.title)

    def test_title(self):
        content = 'some random text'
        page = StaticPage.objects.create(key='foo', title='foo', content=content)
        response = self.client.get(page.get_absolute_url())

        self.assertIn(content, response.context['content'])


class TestStaticPageOverview(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        self.page = StaticPage.objects.create(key='foo', title='foo55998')

    def test_with_permissions(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = self.client.get('/pages/')
        self.assertContains(response, 'foo55998', status_code=200)

    def test_status_code_without_permissions(self):
        response = self.client.get('/pages/')
        self.assertEqual(response.status_code, 403)


class TestStaticPageEdit(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        self.page = StaticPage.objects.create(key='foo', title='foo')

    def test_status_code_with_permissions(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = self.client.get(self.page.get_absolute_url('edit'))
        self.assertEqual(response.status_code, 200)

    def test_status_code_without_permissions(self):
        response = self.client.get(self.page.get_absolute_url('edit'))
        self.assertEqual(response.status_code, 403)

    def test_create_status_code_without_permissions(self):
        response = self.client.get(href('portal', 'page', 'new'))
        self.assertEqual(response.status_code, 403)

    def test_create_status_code_with_permissions(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = self.client.get(href('portal', 'page', 'new'))
        self.assertEqual(response.status_code, 200)

    def test_create_page__object_in_db(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        self.client.post(href('portal', 'page', 'new'),
                                    {'send': 'Send', 'title': 'foo2',
                                     'content': 'My great content'})

        StaticPage.objects.get(key='foo2')  # will raise an error, if missing

    def test_create_page__redirect_url(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = self.client.post(href('portal', 'page', 'new'),
                                    {'send': 'Send', 'title': 'foo2',
                                     'content': 'My great content'})

        self.assertEqual(response.url, href('portal', 'foo2'))

    def test_create_page__success_message(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        response = self.client.post(href('portal', 'page', 'new'),
                                    {'send': 'Send', 'title': 'foo2',
                                     'content': 'My great content'},
                                    follow=True)

        msg = 'The page “{}” was created successfully.'.format('foo2')
        self.assertContains(response, msg)

    def test_edit_page__success_message(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        new_title = 'foo2'
        response = self.client.post(self.page.get_absolute_url('edit'),
                                    {'send': 'Send', 'title': new_title,
                                     'content': 'My great content',
                                     'key': self.page.key}, follow=True)

        msg = f'The page “{new_title}” was changed successfully.'
        self.assertContains(response, msg)

    def test_edit_page__redirect_url(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        new_title = 'foo2'
        response = self.client.post(self.page.get_absolute_url('edit'),
                                    {'send': 'Send', 'title': new_title,
                                     'content': 'My great content',
                                     'key': self.page.key})

        self.assertEqual(response.url, href('portal', self.page.key))

    def test_preview(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_staticpage', registered_group)

        content = 'My great content'
        response = self.client.post(href('portal', 'page', 'new'),
                                    {'preview': 'Preview', 'title': 'foo3',
                                     'content': content})

        self.assertContains(response, content)
        self.assertContains(response, '<div class="preview">')


class TestEditGlobalPermissions(TestCase):
    client_class = InyokaClient

    @staticmethod
    def get_url(group_name):
        return href('portal', 'group', group_name, 'edit', 'global_permissions')

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.local', 'user', False)
        self.client.login(username='user', password='user')

        self.group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        self.url = self.get_url(self.group.name)

    def _permissions_for_user(self):
        assign_perm('auth.change_group', self.group)

    def test_anonymous_user(self):
        response = self.client_class().get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith("/login/?next=/group/registered/edit/global_permissions/"))

    def test_missing_permissions(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)

    def test_not_existing_group__404(self):
        self._permissions_for_user()
        self.url = self.get_url('not_existing')

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)

    def test_get(self):
        self._permissions_for_user()
        response = self.client.get(self.url)

        self.assertContains(response,
                            '<input type="checkbox" name="auth_permissions" value="auth.change_group"')

    def test_post(self):
        self._permissions_for_user()
        response = self.client.post(self.url, {}, follow=True)

        # 403 is OK, as we just removed all permissions  of the Registered group via the post request
        self.assertContains(response, 'The group “registered” was changed successfully.', status_code=403)


class TestEditForumPermissions(TestCase):
    client_class = InyokaClient

    @staticmethod
    def get_url(group_name):
        return href('portal', 'group', group_name, 'edit', 'forum_permissions')

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.local', 'user', False)
        self.client.login(username='user', password='user')

        self.group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        self.url = self.get_url(self.group.name)

    def _permissions_for_user(self):
        assign_perm('auth.change_group', self.group)

    def test_anonymous_user(self):
        response = self.client_class().get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith("/login/?next=/group/registered/edit/forum_permissions/"))

    def test_missing_permissions(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)

    def test_not_existing_group__404(self):
        self._permissions_for_user()
        self.url = self.get_url('not_existing')

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)

    def test_get(self):
        forum = Forum.objects.create(name='Forum 1')
        self._permissions_for_user()
        response = self.client.get(self.url)

        self.assertContains(response, forum.name, html=True)

    def test_post(self):
        Forum.objects.create(name='Forum 1')
        self._permissions_for_user()
        response = self.client.post(self.url, {}, follow=True)

        self.assertContains(response, 'The group “registered” was changed successfully.')


class TestConfigView(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get_with_permissions(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_storage', registered_group)

        response = self.client.get('/config/')
        self.assertContains(response, 'General settings', status_code=200)
        self.assertContains(response, 'Release-Countdown', status_code=200)


    def test_post_with_permissions(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_storage', registered_group)

        response = self.client.post('/config/', {})
        self.assertContains(response, 'Your settings have been changed successfully.', status_code=200)

    def test_status_code_without_permissions(self):
        response = self.client.get('/config/')
        self.assertEqual(response.status_code, 403)


class TestCalendarIcal(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        d = datetime(2024, 10, 10, 0, 0, 0, 0, tzinfo=timezone.utc)
        self.event = Event.objects.create(name='Event 1',
                                          start=d,
                                          end=d + timedelta(hours=1),
                                          author=self.user,
                                          visible=True)

    @freeze_time('2024-11-17 00:00:00')
    def test_get(self):
        response = self.client.get(f'/calendar/{self.event.slug}/ics/')
        ical_content = '''BEGIN:VCALENDAR\r
BEGIN:VEVENT\r
SUMMARY:Event 1\r
DTSTART:20241010T000000Z\r
DTEND:20241010T010000Z\r
DTSTAMP:20241117T000000Z\r
UID:2024/10/10/event-1\r
LOCATION:\r
END:VEVENT\r
END:VCALENDAR\r\n'''
        self.assertEqual(response.status_code, 200)

        self.maxDiff = None
        self.assertEqual(response.content.decode(), ical_content)

    def test_post(self):
        response = self.client.post(f'/calendar/{self.event.slug}/ics/', {})
        self.assertEqual(response.status_code, 405)

    def test_get_no_permission(self):
        self.event.visible = False
        self.event.save()

        response = self.client.get(f'/calendar/{self.event.slug}/ics/')
        self.assertEqual(response.status_code, 404)

    def test_not_existing(self):
        response = self.client.get('/calendar/not_existing/ics/')
        self.assertEqual(response.status_code, 404)


class TestCalendarDetail(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        d = datetime(2024, 10, 10, 0, 0, 0, 0, tzinfo=timezone.utc)
        self.event = Event.objects.create(name='Event 1',
                                          start=d,
                                          end=d + timedelta(hours=1),
                                          author=self.user,
                                          visible=True)

    def test_get(self):
        response = self.client.get(f'/calendar/{self.event.slug}/')
        self.assertContains(response, self.event.name)

    def test_get_invisible_with_permission(self):
        self.event.visible = False
        self.event.save()

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_event', registered_group)

        response = self.client.get(f'/calendar/{self.event.slug}/')
        self.assertContains(response, self.event.name)
        self.assertContains(response, 'This event is not visible for regular users.')

    def test_get_invisible_without_permission(self):
        self.event.visible = False
        self.event.save()

        response = self.client.get(f'/calendar/{self.event.slug}/')
        self.assertEqual(response.status_code, 404)

    def test_not_existing(self):
        response = self.client.get('/calendar/not_existing/')
        self.assertEqual(response.status_code, 404)


class TestCalendarMonth(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

        d = datetime(2024, 10, 10, 0, 0, 0, 0, tzinfo=timezone.utc)
        self.event = Event.objects.create(name='Event 1',
                                          start=d,
                                          end=d + timedelta(hours=1),
                                          author=self.user,
                                          visible=True)

    def test_get(self):
        response = self.client.get('/calendar/2024/10/')
        self.assertContains(response, self.event.name)

    def test_not_existing__too_early_year(self):
        response = self.client.get('/calendar/1899/1/')
        self.assertEqual(response.status_code, 404)

    def test_not_existing__not_existing_month(self):
        response = self.client.get('/calendar/1998/13/')
        self.assertEqual(response.status_code, 404)

        response = self.client.get('/calendar/1998/0/')
        self.assertEqual(response.status_code, 404)


class TestFeedSelector(TestCase):
    client_class = InyokaClient

    def test_get(self):
        response = self.client.get('/feeds/')

        self.assertContains(response, 'Generate feed')

    def test_queries(self):
        with self.assertNumQueries(9):
            self.client.get('/feeds/')

    def test_get_wiki(self):
        response = self.client.get('/feeds/wiki/')

        self.assertContains(response, 'Generate feed')
        self.assertNotContains(response, 'action="/feeds/planet/"')

    def test_get_invalid_forum(self):
        response = self.client.post('/feeds/forum/', {'count': '25', 'mode': 'short', 'forum': '<abc>'})

        self.assertFormError(response.context['form'], 'forum', errors=['Select a valid choice. <abc> is not one of the available choices.'])
        self.assertContains(response, 'Select a valid choice. &lt;abc&gt; is not one of the available choices.') # check escaping

    def test_get_invalid_topic__with_null_bytes(self):
        response = self.client.post('/feeds/forum/', {'count': '25', 'mode': 'short', 'topic': "a%00.b"})

        self.assertFormError(response.context['form'], 'topic', errors=['This topic does not exist.'])

    def test_post(self):
        response = self.client.post('/feeds/forum/', {'count': '25', 'mode': 'short'})
        self.assertRedirects(response, f'http://forum.{settings.BASE_DOMAIN_NAME}/feeds/short/25/', fetch_redirect_response=False)

    def test_post_without_app(self):
        response = self.client.post('/feeds/', {'mode': 'short'})
        self.assertEqual(response.status_code, 400)

    def test_post_invalid_app(self):
        response = self.client.post('/feeds/bar/', {'mode': 'short'})
        self.assertEqual(response.status_code, 400)


class TestGroupView(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get(f'/group/{settings.INYOKA_REGISTERED_GROUP_NAME}/')
        self.assertEqual(response.status_code, 404)

    def test_get__with_permission(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get(f'/group/{settings.INYOKA_REGISTERED_GROUP_NAME}/')
        self.assertContains(response, settings.INYOKA_REGISTERED_GROUP_NAME)

        response = self.client.get(f'/group/{settings.INYOKA_REGISTERED_GROUP_NAME}/2/')
        self.assertEqual(response.status_code, 404)

    def test_get__with_permission_paginated(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        for i in range(20):
            User.objects.register_user(f'user-{i}', f'user{i}@example.com', 'user', False)

        response = self.client.get(f'/group/{settings.INYOKA_REGISTERED_GROUP_NAME}/2/')
        self.assertContains(response, 'user-19')


class TestGroupList(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get(self):
        response = self.client.get('/groups/')
        self.assertContains(response, settings.INYOKA_REGISTERED_GROUP_NAME)

    def test_get__pagination(self):
        for i in range(60):
            Group.objects.create(name=f'group-{i}')

        response = self.client.get('/groups/2/')
        self.assertContains(response, 'group-58')


class TestMemberList(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get(self):
        response = self.client.get('/users/')
        self.assertContains(response, self.user.username)

    def test_get__paginated(self):
        for i in range(25):
            User.objects.register_user(f'user-{i}', f'user{i}@example.com', 'user', False)

        response = self.client.get('/users/2/')
        self.assertContains(response, 'user-22')

    def test_post__no_permission(self):
        response = self.client.post('/users/', {})
        self.assertContains(response, 'You need to be logged in before you can continue.', status_code=403)

    def test_post__invalid_form(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/users/', {'user': ''})

        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context['form'], 'user', errors=['This field is required.'])

    def test_post__with_permission(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/users/', {'user': self.user.username}, follow=True)
        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/user/user/edit/')

    def test_post__with_permission__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/users/', {'user': 'barfoobaz158'}, follow=True)
        self.assertContains(response, 'The user “barfoobaz158” does not exist.')


class TestResendActivationMail(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/users/resend_activation_mail/user/')
        self.assertEqual(response.status_code, 403)

    def test_get(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/users/resend_activation_mail/user/', follow=True)
        self.assertContains(response, 'was already activated')

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/users/resend_activation_mail/user_not_existing', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__not_activated_user(self):
        self.user.status = User.STATUS_INACTIVE
        self.user.save()

        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/users/resend_activation_mail/user/', follow=True)
        self.assertContains(response, 'The email with the activation key was resent.')
        self.assertEqual(len(mail.outbox), 1)


class TestUserNewView(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/new/')
        self.assertEqual(response.status_code, 403)

    def test_get(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.add_user', registered_group)

        response = self.client.get('/user/new/', follow=True)
        self.assertContains(response, 'Create user')

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.add_user', registered_group)
        assign_perm('portal.change_user', registered_group)

        data = {
            'username': 'foobar193',
            'password': '12345',
            'confirm_password': '12345',
            'email': 'foobar193@local.test',
            'authenticate': False
        }
        response = self.client.post('/user/new/', data=data, follow=True)
        self.assertContains(response, 'was successfully created. You can now edit more details.')
        self.assertEqual(User.objects.filter(username='foobar193').count(), 1)


class TestUserEditGroups(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/edit/groups/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/edit/groups/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/edit/groups/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/user/user/edit/groups/', data={'groups': registered_group.id}, follow=True)
        self.assertContains(response, 'were successfully changed.')

class TestUserEditStatus(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/edit/status/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/edit/status/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/edit/status/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/user/user/edit/status/', data={'status': User.STATUS_BANNED}, follow=True)
        self.assertContains(response, 'was successfully changed.')

        self.user.refresh_from_db()
        self.assertEqual(self.user.status, User.STATUS_BANNED)


class TestUserEditSettings(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/edit/settings/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/edit/settings/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/edit/settings/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/user/user/edit/settings/', data={'timezone': 'Europe/Prague'}, follow=True)
        self.assertContains(response, 'were successfully changed.')

        self.user.refresh_from_db()
        self.assertEqual(self.user.settings.get('show_thumbnails'), False)


class TestUserEditProfile(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/edit/profile/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/edit/profile/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/edit/profile/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.post('/user/user/edit/profile/', data={'username': 'euprag', 'email': self.user.email}, follow=True)
        self.assertContains(response, 'was changed successfully')

        self.user.refresh_from_db()
        self.assertEqual(self.user.username, 'euprag')


class TestUserEdit(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/edit/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/edit/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/edit/', follow=True)
        self.assertEqual(response.status_code, 200)


class TestUserCPSubscriptions(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get(self):
        response = self.client.get('/usercp/subscriptions/', follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'You did not yet subscribed to any topics or articles.')

        with self.subTest('link sidebar wiki filter'):
            self.assertContains(response, f'<a href="http://{settings.BASE_DOMAIN_NAME}/usercp/subscriptions/page/">Wiki page</a>')

    def test_get__filter_by_type(self):
        response = self.client.get('/usercp/subscriptions/article/', follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'You did not yet subscribed to any topics or articles.')

        with self.subTest('link sidebar wiki filter'):
            self.assertContains(response, f'<a href="http://{settings.BASE_DOMAIN_NAME}/usercp/subscriptions/page/">Wiki page</a>')

    def _create_subscription(self):
        forum1 = Forum.objects.create(name='Forum 1')
        self.topic = Topic.objects.create(title='A test Topic', author=self.user,
                                          forum=forum1)

        return Subscription.objects.create(user=self.user, content_object=self.topic)

    def test_post__delete(self):
        sub = self._create_subscription()

        data = {'delete': '', 'select': [sub.id]}
        response = self.client.post('/usercp/subscriptions/', data=data, follow=True)
        self.assertContains(response, 'A subscription was deleted.')
        self.assertFalse(Subscription.objects.filter(user=self.user).exists())

    def test_post__mark_read(self):
        sub = self._create_subscription()

        data = {'mark_read': '', 'select': [sub.id]}
        response = self.client.post('/usercp/subscriptions/', data=data, follow=True)
        self.assertContains(response, 'A subscription was marked as read.')


class TestUserCPSettings(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get(self):
        response = self.client.get('/usercp/settings/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        data={'timezone': 'Asia/Seoul'}
        response = self.client.post('/usercp/settings/', data=data, follow=True)
        self.assertContains(response, 'Your settings were successfully changed.')


class TestUserMail(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get__no_permission(self):
        response = self.client.get('/user/user/mail/')
        self.assertEqual(response.status_code, 403)

    def test_get__not_existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user_not_existing/mail/', follow=True)
        self.assertEqual(response.status_code, 404)

    def test_get__existing_user(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        response = self.client.get('/user/user/mail/', follow=True)
        self.assertEqual(response.status_code, 200)

    def test_post(self):
        registered_group = Group.objects.get(name=settings.INYOKA_REGISTERED_GROUP_NAME)
        assign_perm('portal.change_user', registered_group)

        data = {'text': 'just some random string of text'}
        response = self.client.post('/user/user/mail/', data=data, follow=True)
        self.assertContains(response, 'was sent successfully.')

        msg = mail.outbox[0]
        self.assertIn('Message from user', msg.subject)
        self.assertIn('just some random string of text', msg.body)


class TestActivate(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)

    def test_get__not_existing_user(self):
        response = self.client.get('/activate/foobarbaz_user/test_key/', follow=True)
        self.assertContains(response, 'does not exist.')

    def test_get__logged_in(self):
        self.client.login(username='user', password='user')
        response = self.client.get('/activate/user/test_key/', follow=True)
        self.assertContains(response, 'You cannot enter an activation key when you are logged in.')

    def test_get__activate(self):
        key = gen_activation_key(self.user)
        self.user.status = User.STATUS_INACTIVE
        self.user.save()
        response = self.client.get(f'/activate/user/{key}/', follow=True)
        self.assertContains(response,
                            'Your account was successfully activated.')

        self.user.refresh_from_db()
        self.assertEqual(self.user.status, User.STATUS_ACTIVE)

    def test_get__activate__already_active(self):
        key = gen_activation_key(self.user)
        self.user.status = User.STATUS_ACTIVE
        self.user.save()
        response = self.client.get(f'/activate/user/{key}/', follow=True)
        self.assertContains(response,
                            'Your activation key is invalid.')

    def test_get__activate__user_banned(self):
        key = gen_activation_key(self.user)
        self.user.status = User.STATUS_BANNED
        self.user.save()
        response = self.client.get(f'/activate/user/{key}/', follow=True)
        self.assertContains(response,
                            'Your activation key is invalid.')

    def test_get__activate__invalid_key(self):
        response = self.client.get('/activate/user/test_key/', follow=True)
        self.assertContains(response,
                            'Your activation key is invalid.')


class WhoisOnline(TestCase):
    client_class = InyokaClient

    def setUp(self):
        self.user = User.objects.register_user('user', 'user@example.com', 'user', False)
        self.client.login(username='user', password='user')

    def test_get(self):
        response = self.client.get('/whoisonline/', follow=True)
        self.assertContains(response, '0 Users online')

    def test_post(self):
        response = self.client.post('/whoisonline/', data={}, follow=True)
        self.assertEqual(response.status_code, 405)


class TestTicketViews(TestCase):
    client_class = InyokaClient

    def setUp(self):
        super().setUp()

        self.admin = User.objects.register_user(
            'admin', 'admin@example.com', 'admin', False)
        self.admin.is_superuser = True
        self.admin.save()

        self.user = User.objects.register_user(
            'user', 'user@example.com', 'user', False)

        self.manager = User.objects.register_user(
            'manager', 'manager@example.com', 'manager', False)
        # InyokaAuthBackend only honors group perms, so attach via group.
        self.mgr_group = Group.objects.create(name='ticket-managers')
        assign_perm('forum.manage_tickets_forum', self.mgr_group)
        self.manager.groups.add(self.mgr_group)

        self.forum = Forum.objects.create(name='Forum')
        self.topic = Topic.objects.create(
            title='Topic', author=self.user, forum=self.forum)
        self.post = Post.objects.create(
            text='Post text', author=self.user, topic=self.topic, position=0)

        post_ct = ContentType.objects.get_for_model(Post)
        self.reason = TicketReason.objects.filter(content_type=post_ct).first()

        def make_ticket(state, reporter=None):
            return Ticket.objects.create(
                content_object=self.post,
                reporting_user=reporter or self.user,
                reporting_time=dj_timezone.now(),
                reason=self.reason,
                state=state,
            )

        self.t_open = make_ticket(Ticket.OPEN)
        self.t_in_progress = make_ticket(Ticket.IN_PROGRESS)
        self.t_in_progress.owning_user = self.manager
        self.t_in_progress.save()
        self.t_closed = make_ticket(Ticket.CLOSED)

        self.client.defaults['HTTP_HOST'] = settings.BASE_DOMAIN_NAME
        self.client.login(username='admin', password='admin')

    def test_list_requires_permission(self):
        self.client.logout()
        self.client.login(username='user', password='user')
        response = self.client.get('/tickets/list/')
        self.assertEqual(response.status_code, 403)

    def test_list_default_filter_shows_active(self):
        response = self.client.get('/tickets/list/')
        self.assertEqual(response.status_code, 200)
        ids = {t.id for t in response.context['tickets']}
        self.assertEqual(ids, {self.t_open.id, self.t_in_progress.id})
        self.assertEqual(response.context['current_state'], 'active')

    def test_list_filter_open(self):
        response = self.client.get('/tickets/list/?state=open')
        self.assertEqual({t.id for t in response.context['tickets']},
                         {self.t_open.id})

    def test_list_filter_in_progress(self):
        response = self.client.get('/tickets/list/?state=in_progress')
        self.assertEqual({t.id for t in response.context['tickets']},
                         {self.t_in_progress.id})

    def test_list_filter_closed(self):
        response = self.client.get('/tickets/list/?state=closed')
        self.assertEqual({t.id for t in response.context['tickets']},
                         {self.t_closed.id})

    def test_list_filter_all(self):
        response = self.client.get('/tickets/list/?state=all')
        self.assertEqual(
            {t.id for t in response.context['tickets']},
            {self.t_open.id, self.t_in_progress.id, self.t_closed.id})

    def test_list_filter_all__queries_used(self):
        with self.assertNumQueries(13):
            self.client.get('/tickets/list/?state=all')

    def test_list_invalid_filter_falls_back_to_active(self):
        response = self.client.get('/tickets/list/?state=bogus')
        self.assertEqual(response.context['current_state'], 'active')

    def test_list_pagination(self):
        for _i in range(30):
            Ticket.objects.create(
                content_object=self.post,
                reporting_user=self.user,
                reporting_time=dj_timezone.now(),
                reason=self.reason,
                state=Ticket.OPEN,
            )
        r1 = self.client.get('/tickets/list/?state=open')
        r2 = self.client.get('/tickets/list/2/?state=open')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(len(r1.context['tickets']), 25)
        self.assertEqual(len(r2.context['tickets']), 30 + 1 - 25)

    def test_list__empty_selection(self):
        response = self.client.post(
            '/tickets/list/', {'selected': []})

        self.assertContains(response, 'No tickets selected.')

    def test_close_selected_tickets(self):
        self.client.logout()

        assign_perm('forum.moderate_forum', self.mgr_group, self.forum)
        self.client.login(username='manager', password='manager')

        response = self.client.post(
            '/tickets/list/', {'selected': [self.t_in_progress.id]})

        self.assertEqual(response.status_code, 302)
        self.t_in_progress.refresh_from_db()
        self.assertEqual(self.t_in_progress.state, Ticket.CLOSED)
        self.assertIsNotNone(self.t_in_progress.closed_time)

    def test_ticket_own__not_allowed_method(self):
        response = self.client.get(
            '/tickets/%d/own/' % self.t_open.id)
        self.assertEqual(response.status_code, 405)

    def test_ticket_own(self):
        response = self.client.post(
            '/tickets/%d/own/' % self.t_open.id, follow=False)
        self.assertEqual(response.status_code, 302)
        self.t_open.refresh_from_db()
        self.assertEqual(self.t_open.owning_user, self.admin)
        self.assertEqual(self.t_open.state, Ticket.IN_PROGRESS)

    def test_ticket_own__with_closed_ticket_not_allowed(self):
        response = self.client.post(
            '/tickets/%d/own/' % self.t_closed.id, follow=False)
        self.assertEqual(response.status_code, 403)

    def test_ticket_disown(self):
        self.client.logout()
        self.client.login(username='manager', password='manager')
        response = self.client.post(
            '/tickets/%d/disown/' % self.t_in_progress.id)
        self.assertEqual(response.status_code, 302)
        self.t_in_progress.refresh_from_db()
        self.assertIsNone(self.t_in_progress.owning_user)
        self.assertEqual(self.t_in_progress.state, Ticket.OPEN)

    def test_ticket_disown__not_owner(self):
        response = self.client.post(
            '/tickets/%d/disown/' % self.t_in_progress.id)
        self.assertEqual(response.status_code, 403)

    def test_ticket_disown__closed_ticket(self):
        self.t_closed.owning_user = self.admin
        self.t_closed.save()

        response = self.client.post(
            '/tickets/%d/disown/' % self.t_closed.id)
        self.assertContains(response, 'You cannot edit a closed ticket.', status_code=403)

    def test_edit__not_owner(self):
        response = self.client.get('/tickets/%d/edit/' % self.t_open.id)
        self.assertEqual(response.status_code, 403)

    def test_edit__ticket_closed(self):
        self.t_closed.owning_user = self.admin
        self.t_closed.save()

        response = self.client.get('/tickets/%d/edit/' % self.t_closed.id)
        self.assertContains(response, 'You cannot edit a closed ticket.', status_code=403)

    def test_edit__not_existing_ticket(self):
        response = self.client.get('/tickets/913379/edit/')
        self.assertEqual(response.status_code, 404)

    def test_edit__get(self):
        self.t_in_progress.owning_user = self.admin
        self.t_in_progress.save()

        response = self.client.get('/tickets/%d/edit/' % self.t_in_progress.id)
        self.assertEqual(response.status_code, 200)

    def test_edit__post(self):
        self.t_in_progress.owning_user = self.admin
        self.t_in_progress.save()

        response = self.client.post('/tickets/%d/edit/' % self.t_in_progress.id, data={'owner_comment': 'foo'}, follow=True)
        self.assertContains(response, 'The ticket comment was saved.')

        self.t_in_progress.refresh_from_db()
        self.assertEqual(self.t_in_progress.owner_comment, 'foo')

        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/tickets/list/')

    def test_ticketreason_list_get(self):
        response = self.client.get('/ticketreason/list/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.reason, list(response.context['reasons']))

    def test_ticketreason_delete(self):
        reason = TicketReason.objects.create(content_type=ContentType.objects.get_for_model(Post), reason='reason')

        response = self.client.post(
            f'/ticketreason/{reason.id}/delete/',
            {'confirm': 'Yes'}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(TicketReason.objects.filter(id=reason.id).exists())

    def test_ticketreason_delete_system_defined_blocked(self):
        response = self.client.post(
            '/ticketreason/%d/delete/' % self.reason.id,
            {'confirm': 'Yes'}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(TicketReason.objects.filter(id=self.reason.id).exists())

    def test_ticketreason_new__get(self):
        response = self.client.get('/ticketreason/new/')
        self.assertEqual(response.status_code, 200)

    def test_ticketreason_edit__post(self):
        content_type = ContentType.objects.get_for_model(Post)
        reason = TicketReason.objects.create(content_type=content_type, reason='reason')

        response = self.client.post(f'/ticketreason/{reason.id}/edit/',
                                    data={'content_type': content_type.id, 'reason': 'changed'},
                                    follow=True)
        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/ticketreason/list/')

        reason.refresh_from_db()
        self.assertEqual(reason.reason, 'changed')

    def test_ticket_reason_subscription__get_not_allowed_method(self):
        response = self.client.get('/ticketreason/all/subscribe/')
        self.assertEqual(response.status_code, 405)

    def test_ticket_reason_subscription__subscribe_all(self):
        response = self.client.post('/ticketreason/all/subscribe/', follow=True)
        self.assertRedirects(response, f'http://{settings.BASE_DOMAIN_NAME}/ticketreason/list/')

        self.assertEqual(self.admin.ticketreason_set.count(), 3)

    def test_ticket_reason_subscription__unsubscribe_all(self):
        response = self.client.post('/ticketreason/all/unsubscribe/')
        self.assertRedirects(response,
                             f'http://{settings.BASE_DOMAIN_NAME}/ticketreason/list/')

        self.assertCountEqual(self.admin.ticketreason_set.all(), [])

    def test_ticket_reason_subscription__unsubscribe_one_id(self):
        reason = TicketReason.objects.first()
        reason.subscribers.add(self.admin)
        self.assertCountEqual(self.admin.ticketreason_set.all(), [reason])

        response = self.client.post(f'/ticketreason/{reason.id}/unsubscribe/')
        self.assertRedirects(response,
                             f'http://{settings.BASE_DOMAIN_NAME}/ticketreason/list/')

        self.assertCountEqual(self.admin.ticketreason_set.all(), [])

    def test_ticket_reason_subscription__subscribe_one_id(self):
        reason = TicketReason.objects.first()

        response = self.client.post(f'/ticketreason/{reason.id}/subscribe/', follow=True)
        self.assertRedirects(response,
                             f'http://{settings.BASE_DOMAIN_NAME}/ticketreason/list/')

        self.assertCountEqual(self.admin.ticketreason_set.all(), [reason])
