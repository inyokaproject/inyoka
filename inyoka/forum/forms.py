"""
    inyoka.forum.forms
    ~~~~~~~~~~~~~~~~~~

    Forms for the forum.

    :copyright: (c) 2007-2027 by the Inyoka Team, see AUTHORS for more details.
    :license: BSD, see LICENSE for more details.
"""

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from inyoka.forum.constants import get_distro_choices, get_version_choices
from inyoka.forum.models import Forum, Topic
from inyoka.utils.clamav import validate_file_infection
from inyoka.utils.forms import (
    FILE_ERROR_MESSAGE,
    MultiField,
    StrippedCharField,
    TopicField,
    validate_file_extension,
    validate_forbidden_in_text,
)
from inyoka.utils.sessions import SurgeProtectionMixin
from inyoka.utils.spam import check_form_field
from inyoka.utils.text import slugify


class ForumField(forms.ChoiceField):
    """
    Custom ChoiceField, where a user can select a forum. By default, it only contains forums the user
    can view. Furthermore, all forum categories are excluded, too.

    Returns the selected forum-id (as integer).
    """
    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        self.set_forum_choices()

    def set_forum_choices(self, privilege='forum.view_forum') -> None:
        """
        Generates a hierarchical representation of all forums for a choice field.
        Only forums with at least `privilege` for the current user are taken into
        account.

        Optgroups are used to disable categories in the choice field.
        """
        forums = Forum.objects.get_forums_filtered(self.user, privilege,
                                                   sort=True)

        forums = Forum.get_children_recursive(forums)
        if self.required:
            choices = []
        else:
            choices = [('-', [('', _('All'))])]

        for offset, f in forums:
            if f.is_category:
                choices.append((f.name, []))
            else:
                title = f.name[0] + ' ' + ('   ' * offset) + f.name
                choices[-1][1].append((f.id, title))

        self.choices = choices

    def to_python(self, value) -> int | None:
        """
        As the choice field just contains forum-ids, we cast it to int.
        If it is empty, None will be returned.
        """
        if value in self.empty_values:
            return None

        try:
            v = int(value)
        except ValueError:
            raise ValidationError(
                self.error_messages["invalid_choice"],
                code="invalid_choice",
                params={"value": value},
            )

        return v


class EditPostForm(SurgeProtectionMixin, forms.Form):
    """
    Allows the user to edit the text of a post.
    This form takes the additional keyword argument `is_first_post`.
    It's generally used together with `AddAttachmentForm`.
    """
    text = StrippedCharField(widget=forms.Textarea, strip=False)
    # the following fields only appear if the post is the first post of the
    # topic.
    #: the user can select, whether the post's topic should be sticky or not.
    sticky = forms.BooleanField(required=False)
    title = forms.CharField(widget=forms.TextInput(attrs={'spellcheck': 'true',}),
                            max_length=100)
    ubuntu_version = forms.ChoiceField(required=False)
    ubuntu_distro = forms.ChoiceField(required=False)

    surge_protection_timeout = settings.FORUM_SURGE_PROTECTION_TIMEOUT

    def __init__(self, is_first_post, needs_spam_check, request, *args, **kwargs):
        self.needs_spam_check = needs_spam_check
        self.request = request
        super().__init__(*args, **kwargs)
        self.fields['ubuntu_version'].choices = get_version_choices()
        self.fields['ubuntu_distro'].choices = get_distro_choices()
        if not is_first_post:
            for k in ['sticky', 'title', 'ubuntu_version', 'ubuntu_distro']:
                del self.fields[k]

        if not self.request.user.is_team_member:
            self.fields['text'].validators.append(validate_forbidden_in_text)

    def clean_text(self):
        if 'send' in self.data:
            return check_form_field(self, 'text', self.needs_spam_check, self.request, 'forum-post')


class NewTopicForm(SurgeProtectionMixin, forms.Form):
    """
    Allows the user to create a new topic. It provides the following fields:

    `title`
        The title of the topic.

    `text`
        The text of the first post inside the topic.

    `polls`
        A list of new polls bound to this topic.

    `ubuntu_version`
        The ubuntu version the user has.

    `ubuntu_distro`
        The ubuntu distribution the user has.

    It's used together with `AddAttachmentForm` in general.
    """
    title = StrippedCharField(widget=forms.TextInput(attrs={'spellcheck': 'true',}),
                              max_length=100)
    text = StrippedCharField(widget=forms.Textarea, strip=False)
    ubuntu_version = forms.ChoiceField(required=False)
    ubuntu_distro = forms.ChoiceField(required=False)
    sticky = forms.BooleanField(required=False)

    surge_protection_timeout = settings.FORUM_SURGE_PROTECTION_TIMEOUT

    def __init__(self, force_version, needs_spam_check, request, *args, **kwargs):
        self.force_version = force_version
        self.needs_spam_check = needs_spam_check
        self.request = request
        super().__init__(*args, **kwargs)
        self.fields['ubuntu_version'].choices = get_version_choices()
        self.fields['ubuntu_distro'].choices = get_distro_choices(True)

        if not self.request.user.is_team_member:
            self.fields['text'].validators.append(validate_forbidden_in_text)

    def clean_ubuntu_version(self):
        ubuntu_version = self.cleaned_data.get('ubuntu_version', None)
        if self.force_version and not ubuntu_version:
            raise forms.ValidationError(forms.fields.Field.
                                        default_error_messages['required'])
        return ubuntu_version

    def clean_ubuntu_distro(self):
        ubuntu_distro = self.cleaned_data.get('ubuntu_distro', None)
        if self.force_version and not ubuntu_distro:
            raise forms.ValidationError(forms.fields.Field.
                                        default_error_messages['required'])
        return ubuntu_distro

    def clean_text(self):
        if 'send' in self.data:
            return check_form_field(self, 'text', self.needs_spam_check, self.request, 'forum-post')


class MoveTopicForm(forms.Form):
    """
    This form gives the user the possibility to select a new forum for a
    topic.
    """
    edit_post = forms.BooleanField(required=False, label=_('Edit first post afterwards'))

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user')
        self.current_forum = kwargs.pop('current_forum')
        super().__init__(*args, **kwargs)
        self.fields['forum'] = ForumField(user=user)

    def clean_forum(self):
        new_forum_id = self.cleaned_data['forum']
        if new_forum_id == self.current_forum.id:
            raise forms.ValidationError(_('The topic is already in this '
                                          'forum'))

        return Forum.objects.get(id=new_forum_id)


class SplitTopicForm(forms.Form):
    """
    This form used on the split topic page gives the user the choice whether
    the posts should be moved into an existing or a new topic.
    """
    action = forms.ChoiceField(choices=(('add', ''), ('new', '')))
    new_title = forms.CharField(max_length=Topic.TITLE_MAX_LENGTH)
    topic_to_move = TopicField()
    #: version info. defaults to the values set in the old topic.
    ubuntu_version = forms.ChoiceField(required=False)
    ubuntu_distro = forms.ChoiceField(required=False)
    edit_post = forms.BooleanField(required=False, label=_('Edit first post afterwards'))

    use_required_attribute = False

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user')
        super().__init__(*args, **kwargs)
        self.fields['forum'] = ForumField(user=user)

        self.fields['ubuntu_version'].choices = get_version_choices()
        self.fields['ubuntu_distro'].choices = get_distro_choices()

    def clean(self):
        data = self.cleaned_data
        if data.get('action') == 'new':
            self._errors.pop('topic_to_move', None)
        elif data.get('action') == 'add':
            self._errors.pop('new_title', None)
            self._errors.pop('forum', None)
        return data

    def clean_forum(self):
        forum = Forum.objects.get(id=self.cleaned_data.get('forum'))
        return forum


class AddAttachmentForm(forms.Form):
    """
    Allows the user to upload new attachments.  It provides the following fields:

    `attachment`
        A file field for the uploaded file.

    `filename`
        The target filename.  If this is left blank the original filename
        is used for the server too.

    `override`
        A checkbox for the override flag.  If this is true a filename with
        the same name is overridden (A new revision is created)

    `description`
        The description of the attachment as textarea.
    """
    attachment = forms.FileField(validators=[validate_file_infection, validate_file_extension],
                                 error_messages=FILE_ERROR_MESSAGE)
    filename = forms.CharField(max_length=512, required=False)
    override = forms.BooleanField(required=False)
    comment = forms.CharField(label=gettext_lazy('Description'), required=False)

    use_required_attribute = False


class AddPollForm(forms.Form):
    question = forms.CharField(max_length=250, widget=forms.TextInput(attrs={'size': '60'}))
    multiple = forms.BooleanField(required=False)
    options = MultiField((forms.CharField(max_length=250, widget=forms.TextInput(attrs={'size': '50'})),))
    duration = forms.IntegerField(min_value=1, max_value=3650, required=False,
                                  widget=forms.TextInput(attrs={'size': '3'}))

    use_required_attribute = False


class ReportTopicForm(forms.Form):
    """
    Allows the user to report the moderators a topic.
    It's only field is a text field where the user can write why he thinks
    that the moderators should have a look at this topic.
    """
    text = forms.CharField(label=gettext_lazy('Reason'),
                           widget=forms.Textarea(attrs={'spellcheck': 'true'}))


class ReportListForm(forms.Form):
    """
    This form lets the moderator select a bunch of topics for removing the
    reported flag.
    """
    selected = forms.MultipleChoiceField()


class EditForumForm(forms.ModelForm):
    class Meta:
        model = Forum
        fields = [
            'name',
            'slug',
            'description',
            'parent',
            'position',
            'newtopic_default_text',
            'force_version',
            'user_count_posts',
            'support_group',
            'welcome_title',
            'welcome_text']

    def clean_welcome_title(self):
        data = self.cleaned_data
        if data.get('welcome_text') and not data.get('welcome_title'):
            raise forms.ValidationError(gettext_lazy('You must enter a title '
                'in order to set the welcome message'))
        return data['welcome_title']

    def clean_welcome_msg_text(self):
        data = self.cleaned_data
        if data.get('welcome_title') and not data.get('welcome_text'):
            raise forms.ValidationError(gettext_lazy('You must enter a text '
                'in order to set the welcome message'))
        return data['welcome_text']

    def clean_slug(self):
        data = slugify(self.cleaned_data['slug'])
        if data == 'new':
            raise forms.ValidationError(gettext_lazy('“new” is not a valid forum slug'))
        return data
