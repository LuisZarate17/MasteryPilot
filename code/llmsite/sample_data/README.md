# Sample data

Fictional examples showing the file formats the management commands expect.
Every name, school, and email address here is made up (`example.invalid` is a
reserved domain that can never resolve), and the passwords are placeholders
that Django's password validators will reject on purpose.

`students.sample.csv` is the input format for:

```
python manage.py import_students sample_data/students.sample.csv
```

Columns: `username`, `password`, `full_name`, `email`, `grade`, `school`,
`course`, `teacher`. `school` must already exist; `course` and `teacher` (a
teacher's username) enrol the student in that teacher's section of the course,
so create the school, course and section first. Leave all three blank to import
a student with no enrolment.

**Never commit a real roster.** Student names, schools, and passwords are
personal data — keep the real CSV outside the repository, import it, then
delete it. Passwords are transmitted in plaintext in this file, so treat it as
a credential while it exists and have students change theirs on first login.
