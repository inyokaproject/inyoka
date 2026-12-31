from django.db import migrations, models

import inyoka.utils.clamav
import inyoka.utils.forms


class Migration(migrations.Migration):

    dependencies = [
        ("planet", "0009_alter_blog_icon_file_extension_validator"),
    ]

    operations = [
        migrations.AlterField(
            model_name="blog",
            name="icon",
            field=models.ImageField(
                blank=True,
                help_text="Please also check the size of the file. Upload limit is 2.5 MiB.",
                upload_to="planet/icons",
                validators=[
                    inyoka.utils.clamav.validate_file_infection,
                    inyoka.utils.forms.validate_file_extension,
                ],
                verbose_name="Icon",
            ),
        ),
    ]
