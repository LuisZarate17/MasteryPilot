# Admin Operations Guide

## Overview

This guide is for administrators and mentors operating the Django web application. It covers account management, curriculum management, student monitoring, and maintenance tasks.

## Roles

### Admin

Admins can:

- View all teachers, admins, and students.
- Create and delete accounts.
- Edit a student's school and sections.
- Upload, view, and delete files in any course's baseline library, and in any section's library.
- Export chat data for students.
- View student progress and chat history.

### Teacher/Mentor

Teachers can:

- View assigned students.
- View progress for assigned students.
- View chat history for assigned students.
- Upload, view, replace, and delete files in the libraries of their own sections, and choose which of the course's baseline files each section uses.
- Export chat data for assigned students.

Teachers cannot change a course's baseline library or perform full account administration.

## Dashboard Sections

The custom dashboard is the main staff interface. It contains:

- Students (for teachers: the roster, with who may need a check-in)
- Libraries
- Accounts
- Export Data

## Account Management

### Create an account

Admins can create:

- Teacher accounts
- Admin accounts
- Student accounts

Required fields:

- Role
- Username
- Password

Email is optional.

Additional student fields:

- Grade
- Classes

### Delete an account

Admins can delete teacher, admin, or student accounts from the dashboard. The current code prevents an admin from deleting their own account through the custom delete flow. Regular admins (those with an admin profile) can manage teachers, students, and other admins, but they cannot delete a superuser or change a superuser's password; only a superuser can.

### Edit a student

Admins can update:

- School
- Sections (a student is in at most one section of a course, and only sections
  of their own school)

Enrol a student in at least one section before they can chat: a student in no
class cannot start a chat and is told to ask their school to add them to one.

## Curriculum Management

### Supported upload types

- `.txt`
- `.md` — headings become searchable context; fenced code blocks are preserved
- `.json` — a list of `{"title": ..., "content": ...}` records, each indexed separately
- `.pdf`
- `.docx`

A file whose extension is not on this list is rejected. A file that cannot be
read — an encrypted or truncated PDF, say — is skipped during indexing with a
message in the server log, and the rest of the curriculum still indexes.

### Upload limits

- Maximum size: 100 MB

### When changes take effect

Each course has its own search index, kept as a pair of files named
`course_<course id>.faiss` and `course_<course id>_docs.json` in `RAG_INDEX_DIR`
(default `rag_indexes` beside `manage.py`; it must not be inside
`CURRICULUM_ROOT`, and the app must be able to write to it).

Uploading, replacing or deleting a file rebuilds the index of that file's course
only, straight away, in the server process that handled the request and before
the page returns, so the upload or delete takes as long as the rebuild (seconds
for a pilot-sized curriculum, about 40 seconds for the full textbook). Chats
already running in that process use the new index as soon as it is ready. If the
server runs several processes, each of the others picks the change up when a chat
starts (or on its first message after a restart); until then it keeps answering
from the previous index. If the rebuild fails, the page says so and the index is
rebuilt the next time a chat in that course starts. Deleting a course (or a school
and so its courses) deletes the course's index files; deleting a section or a
teacher's account rebuilds the course's index if the section had files. Deleted
documents stop being retrievable once the index is rebuilt and stay gone across
restarts — there is no cached copy to clear by hand.

Switching a baseline file on or off for a section rebuilds nothing: it takes
effect on the section's next chat message.

Files directly in `CURRICULUM_ROOT`, outside the course folders, are no longer
searched. The old single index (`curriculum.faiss` and `curriculum_docs.json`
beside `rag.py`, or wherever `RAG_INDEX_PATH` pointed) is no longer used and can
be deleted. Indexes written by an older version are rebuilt automatically.

### Libraries and storage

Each course has a **baseline** library that every section of the course shares,
and each section has a library of its own. The dashboard's Libraries section
lists the libraries you can open; the school page links to every course's and
section's library.

Uploaded files are stored under the Django `CURRICULUM_ROOT` directory on the
application server, in folders named by id, so renaming a course or teacher never
moves a file:

- `CURRICULUM_ROOT/<school id>/<course id>/baseline/<file>`
- `CURRICULUM_ROOT/<school id>/<course id>/sections/<section id>/<file>`

Deleting a course, section or school deletes its files from disk too, and the
confirmation page says how many files that is.

### Who can perform actions

- The district admin and the school's admin upload, replace, view and delete the files in a course's baseline.
- The district admin, the school's admin and the section's teacher upload, replace, view and delete the files in that section's library.
- The school's admin and the section's teacher choose which baseline files the section uses (On/Off on the section's page). The district admin does not.
- A teacher can read the baseline files of any course they teach a section of, and only their own section's files.
- Uploading a file whose name already exists in the same library is refused unless "Replace a file with the same name" is ticked.
- Uploading a file whose contents are identical to a file already in scope is refused, naming that file: a section's file may not repeat a baseline file of the course or another file of the section, and a baseline file may not repeat another baseline file.

A chat searches one class's files: the course's baseline files the section has
not switched off, plus the section's own. Another section's files, and other
courses' files, are never searched.

## Student Monitoring

A teacher reads only the chats started in their own sections by students who are
still enrolled in that section. Chats with no class (started before classes
existed, or whose section was deleted) and chats from a class the student has
since left can be read by the school's admin and the district admin only. Putting
a student back in a section lets that section's teacher read its old chats again.

### Student list

Staff can open:

- Chat history
- Detailed progress view

### The teacher's roster

A teacher's Students section opens on "Your students": a summary line, a "May need a check-in" panel and a table with one row per student. Each of the teacher's classes a student is in gets a badge:

- "Needs support": at least 5 graded questions in that class and an average below 50%.
- "Check in": at least 5 graded questions and an average below 70%.
- "On track": at least 5 graded questions and 70% or more.
- "Not enough data yet": 1 to 4 graded questions.
- "No quizzes yet": none.

The panel has one card per student and class that needs support or a check-in, worst first, with the quiz average, the number of questions, when the student was last active, and links to the student's chats and progress page. When no one is flagged it says so instead. The Students button in the side navigation carries the number of students who may need a check-in.

Everything is worked out per class and only from the chats in the teacher's own sections. A student at 100% in one class and 0% in another is flagged only by the second class's teacher. Chats with no class never count, and a student who has left a section stops appearing for that teacher.

The district admin and school admins have no roster and see the plain Students table, unless they also teach. A teacher who is also an admin gets the roster for their own classes, and the full table of every student they can see below it, headed "All students" or "All students in your school". Admins open a student's progress page for the whole picture: it counts all of the student's chats and has a "By class" table.

This is a lightweight signal from quiz averages only, not a formal grading system. Quiz answer keys are AI-written and occasionally wrong, so read the chats before deciding.

## Data Export

Chat data can be exported in:

- CSV
- JSON

Export is student-specific. Admins can export any student. Teachers can export only students assigned to them.

## Progress Tracking

Progress is cached in the `StudentProgress` model. It tracks:

- Overall completion percent
- Current module/topic
- Quiz average
- Activity streak
- Last activity
- Session count
- Quiz count
- Message count

## Maintenance Commands

Run these from the Django project context.

### Import students from CSV

```bash
python manage.py import_students <csv_path>
```

A worked example lives at `code/llmsite/sample_data/students.sample.csv`.

Expected CSV fields:

- `username` (required)
- `password` (required)
- `full_name`
- `email`
- `grade`
- `school` (must name an existing school)
- `course`, `teacher` (optional; `teacher` is a username. With `course`, both
  `school` and `teacher` are required: the course must exist in that school and
  that teacher must have a section of it, and the student is enrolled in it.)

A `classes` column is ignored with a warning.

Passwords are checked against Django's password validators. If any row fails
validation the whole import is rolled back and nothing is written, so fix the
reported rows and re-run.

Re-importing an existing username updates their profile but leaves the password
alone — a student who has changed their password keeps it. Pass
`--reset-passwords` to overwrite passwords for existing accounts as well.

The CSV holds plaintext passwords and student personal data. Keep it outside
the repository, and delete it once the import succeeds.

### Refresh student progress

Refresh all users:

```bash
python manage.py refresh_all_progress
```

Refresh students only:

```bash
python manage.py refresh_all_progress --students-only
```

Refresh one user:

```bash
python manage.py refresh_all_progress --user-id <id>
```

## Operational Best Practices

- Use strong passwords for manually created accounts.
- Assign mentors explicitly when student oversight is required.
- Teachers should review who may need a check-in regularly.
- Export student data only for approved operational or reporting reasons.
- Avoid storing exported chat files in unsecured shared locations.
- Keep curriculum documents organized and remove outdated material.

## Administrative Limitations

- A chat message is capped at 4,000 characters, and a student can create at most 10 sessions a minute.
- Login is throttled: 10 wrong passwords for one username, or 50 from one address, within 15 minutes lock that account or address until the oldest failures are 15 minutes old. The lock clears itself, and setting a new password for the account on the dashboard or the school page unlocks it at once. Behind a reverse proxy, set `DJANGO_TRUST_X_FORWARDED_FOR=1` so the per-address limit sees each client rather than the proxy (see `DEPLOYMENT.md`).
- No bulk account UI is present in the dashboard.
- Export is per-student, not bulk by class or date range.
- The application uses SQLite by default.
- Password reset email is configured for console output unless deployment changes it.
