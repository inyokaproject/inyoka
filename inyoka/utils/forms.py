"""
    inyoka.utils.forms
    ~~~~~~~~~~~~~~~~~~

    This file contains extensions for the django forms like special form
    fields.

    :copyright: (c) 2007-2026 by the Inyoka Team, see AUTHORS for more details.
    :license: BSD, see LICENSE for more details.
"""
import hashlib
import logging
import os.path
import re
import urllib.error
import urllib.parse
import urllib.request

from django import forms
from django.conf import settings
from django.core import validators
from django.core.cache import cache
from django.core.exceptions import BadRequest, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db.models.fields.files import FieldFile
from django.forms import (
    DateInput,
    MultipleChoiceField,
    SplitDateTimeWidget,
    TimeInput,
)
from django.forms.widgets import TextInput
from django.utils.translation import gettext as _
from PIL import Image, UnidentifiedImageError

from inyoka.markup.base import StackExhaused, parse
from inyoka.utils.captcha import Captcha
from inyoka.utils.files import sha256_io
from inyoka.utils.logger import logger
from inyoka.utils.mail import is_blocked_host
from inyoka.utils.sessions import SurgeProtectionMixin
from inyoka.utils.storage import storage
from inyoka.utils.text import slugify


def clear_surge_protection(request, form):
    """Clean errors in parent form so that submitting inherited forms
    don't raise any errors.

    This function also cleanup the surge protection timer so
    that we get no nasty hiccups by just submitting an inherited form
    and sending the whole form afterwards.
    """
    # Cleanup errors in parent form if the main form was not send.
    if request.method == 'POST' and 'send' not in request.POST:
        form.errors.clear()
        if 'sp' in request.session:
            if isinstance(form, SurgeProtectionMixin):
                identifier = form.get_surge_protection_identifier()
                request.session['sp'].pop(identifier, None)


def validate_empty_text(value):
    if not value.strip():
        raise forms.ValidationError(_('Text must not be empty'), code='invalid')
    return value


def validate_forbidden_in_text(value: str) -> None:
    """
    Validate text `value` against a list of forbidden values defined in global configuration.
    """

    forbidden_values = storage.get('user_forbidden_values', '')
    text_lower = value.lower()

    for forbidden in forbidden_values.splitlines():
        forbidden = forbidden.strip().lower()

        if forbidden in text_lower:
            raise forms.ValidationError(
                _('Your post contains forbidden content'),
                code='invalid'
            )


def validate_signature(signature):
    """Parse a signature and check if it's valid."""
    def _walk(node):
        if node.is_container:
            for n in node.children:
                _walk(n)
        if not node.allowed_in_signatures:
            raise forms.ValidationError(_('Your signature contains illegal elements'))
        return node
    try:
        text = _walk(parse(signature, True, False)).text.strip()
    except StackExhaused:
        raise forms.ValidationError(_('Your signature contains too many nested elements'))

    sig_len = int(settings.INYOKA_SIGNATURE_MAXIMUM_CHARACTERS)
    sig_lines = int(settings.INYOKA_SIGNATURE_MAXIMUM_LINES)
    if sig_len >= 0 and len(text) > sig_len:
        raise forms.ValidationError(
            _('Your signature is too long, only %(length)s characters '
              'allowed') % {'length': sig_len})
    if sig_lines >= 0 and len(text.splitlines()) > sig_lines:
        raise forms.ValidationError(
            _('Your signature can only contain up to %(num)d lines') % {
                'num': sig_lines})


def validate_gpgkey(value):
    gpgkeyRegex = re.compile('^(0x)?[0-9a-f]{40}$', re.IGNORECASE)
    trimmedValue = value.replace(' ', '')
    if not gpgkeyRegex.match(trimmedValue):
        raise forms.ValidationError(_('"%(fingerprint)s" is not a valid GPG Fingerprint.'),
                              params={'fingerprint': value})


class MultiField(forms.Field):
    """
    This field validates a bunch of values using zero, one or more fields.
    If the value is just one string, a list is created.
    """
    widget = forms.SelectMultiple

    def __init__(self, fields=(), *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields = fields

    def clean(self, value):
        """
        Validates that the value is a list or a tuple.
        """
        if not isinstance(value, (list, tuple)):
            value = [value]

        def _clean(part):
            for field in self.fields:
                part = field.clean(part)
            return part

        return [_clean(part) for part in value]


class UserField(forms.CharField):
    """
    Allows to enter a username as text and validates if the given user exists.
    """

    def prepare_value(self, data):
        """
        Returns the username from the given data.

        data can be:
        - a string, then it has to be the username,
        - None, then the field is empty,
        - a user object, then the username of this user is returned or
        - a user id, then the user is fetched from the database.
        """
        from inyoka.portal.user import User  # prevent circular import

        if isinstance(data, str):
            return data
        elif data is None:
            return ''
        elif isinstance(data, User):
            return data.username
        else:
            # data is the user id
            return User.objects.get(pk=data).username

    def to_python(self, value):
        from inyoka.portal.user import User  # prevent circular import

        if value in validators.EMPTY_VALUES:
            return
        try:
            return User.objects.get(username__iexact=value)
        except (User.DoesNotExist, ValueError):
            raise forms.ValidationError(_('This user does not exist'))


class NativeDateInput(DateInput):
    """
    Uses <input type="date">. Thus, the default format is also
    changed to ISO-like 2017-01-01 (year-month-day).

    If browsers do not support the input-type, the fallback will be the
    default of DateInput: <input type="text">.
    """
    date_format = '%Y-%m-%d'

    def __init__(self):
        super().__init__(attrs={'type': 'date'}, format=self.date_format)


class NativeTimeInput(TimeInput):
    """
    Uses <input type="time">. Thus, the default format is also
    changed to 12:37:31 (hour:minute:second).

    If browsers do not support the input-type, the fallback will be the
    default of TimeInput: <input type="text">.
    """
    time_format = '%H:%M:%S'
    step = 1  # seconds, default 60

    def __init__(self):
        super().__init__(attrs={'type': 'time', 'step': self.step},
                         format=self.time_format)


class NativeSplitDateTimeWidget(SplitDateTimeWidget):
    """
    Uses <input type="time"> for the time field and <input type="date"> for
    the date field. See NativeDateInput and NativeTimeInput for some details.

    Note that the field in the form needs to be a `SplitDateTimeField`.
    """
    time_step = NativeTimeInput.step

    def __init__(self):
        super().__init__(date_attrs={'type': 'date'},
                         date_format=NativeDateInput.date_format,
                         time_attrs={'type': 'time', 'step': self.time_step},
                         time_format=NativeTimeInput.time_format)



class StrippedCharField(forms.CharField):
    default_validators = [validate_empty_text]


class EmailField(forms.EmailField):

    def clean(self, value):
        value = super().clean(value)
        value = value.strip()
        if is_blocked_host(value):
            raise forms.ValidationError(_('The entered e-mail address belongs to a '
                                          'e-mail provider we had to block because of SPAM problems. Please '
                                          'choose another e-mail address'))
        return value


class ForumMulitpleChoiceField(MultipleChoiceField):
    is_category = False

    def __init__(self, *args, **kwargs):
        self.is_category = kwargs.pop('is_category', lambda val: val)
        super().__init__(*args, **kwargs)


class JabberFormField(forms.CharField):

    # NOTE: according to rfc4622 a nodeid is optional. But we require one
    #       'cause nobody should enter a service-jid in the jabber field.
    #       That way we don't need to validate the domain and resid.
    _jabber_re = re.compile(r'(?xi)(?:[a-z0-9!$\(\)*+,;=\[\\\]\^`{|}\-._~]+)@')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.validators.append(
            validators.RegexValidator(regex=self._jabber_re, message=_('The entered Jabber address is invalid. '
                                                                       'Please check your input.'))
        )


class SlugField(forms.CharField):

    def clean(self, value):
        if value:
            value = slugify(value)
            return value.strip() if value else None
        return None


class HiddenCaptchaField(forms.Field):
    """
    A hidden field intended to catch some bots that simply fill every field with some content.
    """
    widget = forms.HiddenInput

    def __init__(self, *args, **kwargs):
        kwargs['required'] = False
        super().__init__(*args, **kwargs)

    def clean(self, value):
        if not value:
            return True
        else:
            raise forms.ValidationError(
                _('You have entered an invisible field '
                  'and were therefore classified as a bot.'))


class ImageCaptchaWidget(TextInput):
    """
    A text input where users enter the captcha value of the associated captcha image.
    The Latter is also rendered in this class.
    """
    template_name = 'forms/widgets/image_captcha.html'

    class Media:
        css = {
            "all": ["style/captcha.css"],
        }

    def __init__(self, captcha_img, *args, **kwargs):
        self.captcha_img = captcha_img
        super().__init__(*args, **kwargs)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context['widget']['captcha_img'] = self.captcha_img
        return context


class ImageCaptchaField(forms.Field):
    """
    Field that checks if the entered value fits the captcha solution.
    """

    def __init__(self, captcha_solution, *args, **kwargs):
        self.solution = captcha_solution

        super().__init__(*args, **kwargs)

    def clean(self, value):
        value = super().clean(value)

        if value and value == self.solution:
            return True
        raise forms.ValidationError(_('The entered CAPTCHA was incorrect.'))


class CaptchaWidget(forms.MultiWidget):
    """
    Custom widget for CaptchaField.
    """
    def __init__(self, captcha_img, attrs=None):
        """
        Pass a `captcha_img` from the parent captcha field to the widget.

        The HiddenInput is a honey-pot.
        """
        widgets = ImageCaptchaWidget(captcha_img), forms.HiddenInput
        super().__init__(widgets, attrs)

    def decompress(self, value):
        """
        Decompress always defaults to empty, as the user should enter the captcha
        (like a password) and the hidden input should always be empty.
        """
        return [None, None]


class CaptchaField(forms.MultiValueField):
    """
    Allows adding a captcha to a form. It consists of two fields:

     * a field to insert the value of the captcha. It also includes the captcha image.
     * a hidden field intended to catch some bots that simply fill every field with some content.

    Instantiate a `CaptchaField` in the `__init__` of the form, because this field needs
    the current user session as an init-parameter.
    """

    def __init__(self, session, *args, **kwargs) -> None:
        self.session = session
        self.captcha = cache.get_or_set(self._session_cache_key(), Captcha)
        logging.debug(f'captcha solution {self.captcha.solution}')

        self.widget = CaptchaWidget(captcha_img=self.captcha.get_base64_image())
        kwargs['require_all_fields'] = False # HiddenCaptchaField is not required
        fields = (
            ImageCaptchaField(captcha_solution=self.captcha.solution),
            HiddenCaptchaField(),
        )
        super().__init__(fields, *args, **kwargs)

    def compress(self, data_list) -> bool:
        """
        Returns, whether the captcha was filled valid. If all fields are valid,
        both should return `True`.

        In case of an error, `ImageCaptchaField` and `HiddenCaptchaField` raise
        a `ValidationError` themselves.
        """
        return all(data_list)

    def _session_cache_key(self) -> str:
        """Returns a unique cache key. The key is scoped to the portal."""
        return f'/portal/captcha/{self._session_hash()}'

    def _session_hash(self) -> str:
        """
        Returns a unique checksum for the current session.
        It is used for a unique cache key.
        """
        session_key = self.session.session_key
        if not session_key:
            raise BadRequest

        session_hash = hashlib.sha256()
        session_hash.update(session_key.encode())
        return session_hash.hexdigest()

    def delete_cached_captcha(self) -> None:
        """
        Allows views to rotate the captcha (e.g., if it was successfully used or
        the user requests another one).

        This will just remove the captcha of the associated session. Thus, on the next
        request a new captcha is created.
        """
        cache.delete(self._session_cache_key())
        self.captcha = None


class TopicField(forms.CharField):
    """Uses a URL or slug of a topic and returns the matching topic object."""

    label = _('URL of the topic')

    def __init__(self, user=None, *args, **kwargs) -> None:
        """
        If the optional parameter `user` is passed, it is checked,
        whether the user has permissions to view the topic.
        """
        self.user = user
        super().__init__(*args, **kwargs)

    def clean(self, value):
        value = super().clean(value)

        if not value:
            return None

        # Allow URL based Slugs
        try:
            slug = urllib.parse.urlparse(value)[2].split('/')[2]
        except IndexError:
            slug = urllib.parse.unquote(value)
            slug = slug.replace('\x00', '')

        from inyoka.forum.models import Topic  # prevent circular import
        try:
            topic = Topic.objects.select_related('forum').get(slug=slug)
        except Topic.DoesNotExist:
            raise forms.ValidationError(_('This topic does not exist.'))

        if self.user and not self.user.has_perm('forum.view_forum', topic.forum):
            raise forms.ValidationError(_('This topic does not exist.'))

        return topic


def validate_file_extension(file: FieldFile | UploadedFile) -> None:
    """
    Validator function which checks on an uploaded file if the file extension
      - fits to the mime from file itself and
      - fits to the mime send in the HTTP request

    It only checks the extension for
      - PDF,
      - a subset of images supported by pillow which are commonly used, and
      - text file

    All other file extensions must be considered as unknown by the webserver.
    Good mitigations are f.e. to add no sniff in the header and
    to force downloads of the file.

    This method can be used in a django form field.
    Simple example usage:
      - inside a form
        ``upload_file = forms.FileField(validators=[validate_file_extension])``
      - inside a model
        ``document = models.FileField(validators=[validate_file_extension])``
    """
    ext = os.path.splitext(file.name)[1]
    ext = ext.lower()

    logger.info(file.name, 'sha256:', sha256_io(file), 'ext', ext)

    if not ext:
        raise ValidationError(_('File has no file extension.'))

    file.seek(0)

    if ext == '.pdf':
        mimetype = 'application/pdf'
        ext_fits_file_mime = file.read(5) == b"%PDF-"
        file.seek(0)

    elif ext in Image.registered_extensions():
        try:
            img = Image.open(file, formats=('AVIF','GIF','JPEG','PNG','WEBP'))
        except UnidentifiedImageError:
            raise ValidationError(_('Invalid image.'))

        try:
            img.verify()
        except (OSError, SyntaxError) as e: # see f.e. pillow's PngImagePlugin
            logger.error(e)
            img.close()
            raise ValidationError(_('Corrupted image.'))


        logger.info('dimensions in px (width, height)', img.size)

        mimetype = img.get_format_mimetype()

        pillow_format_from_ext = Image.registered_extensions()[ext]
        ext_fits_file_mime = pillow_format_from_ext == img.format

        # explicitly don't close img here, as file can be used again by django

    elif ext == '.txt':
        mimetype = 'text/plain'
        ext_fits_file_mime = True # just check if HTTP mime fits to txt

    else:
        # stop checking for details on all other files
        return


    logger.info(f'mimetype: {mimetype}')

    if not ext_fits_file_mime:
        raise ValidationError(_('File extension does not fit to the files mime type.'))

    if hasattr(file, "content_type"):
        if mimetype != file.content_type:
            raise ValidationError(_('Transmitted mimetype does not fit the files mimetype.'))

FILE_SIZE_HELPTEXT = _("Please also check the size of the file. Upload limit is {max_size} MiB.").format(max_size=settings.FILE_UPLOAD_MAX_MEMORY_SIZE/1024/1024)

# provides for filefields a hint to the user that the file could be simply too big and thus is missing in the form
FILE_ERROR_MESSAGE = {"required": " ".join((_("This field is required."), FILE_SIZE_HELPTEXT)), }
