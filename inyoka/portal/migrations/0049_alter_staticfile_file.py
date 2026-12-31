from django.db import migrations, models

import inyoka.utils.clamav
import inyoka.utils.forms


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0048_alter_file_extension_validator"),
    ]

    operations = [
        migrations.AlterField(
            model_name="staticfile",
            name="file",
            field=models.FileField(
                help_text="Please also check the size of the file. Upload limit is 2.5 MiB.",
                upload_to="portal/files",
                validators=[
                    inyoka.utils.clamav.validate_file_infection,
                    inyoka.utils.forms.validate_file_extension,
                ],
                verbose_name="File",
            ),
        ),
    ]
