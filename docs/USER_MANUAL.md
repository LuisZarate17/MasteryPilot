# User Manual

## Overview

This manual describes how students, teachers, and admins use the AI Tutor web application.

## Student Guide

### 1. Sign up or sign in

Students log in with an account an admin created or imported for them. Sign-up is off by default; a site owner can turn on the signup page by setting `DJANGO_ALLOW_SIGNUP=1`, which lets anyone who can reach the server create a student account.

When signup is on, the form may request:

- Username
- Full name
- Email
- Password
- School
- Grade
- Classes

#### If sign-in is locked

After 10 wrong passwords for the same username within 15 minutes, sign-in for that account is refused, even with the right password, and the page says "Too many failed sign-ins. Try again in about N minutes." Nothing needs to be done: the lock clears itself as the failed attempts pass the 15-minute mark, and attempts made while locked do not extend it. An admin who sets a new password for the account on the dashboard or the school page unlocks it at once.

### 2. Start at the landing page

After login, students are taken to the landing page. This page shows:

- Welcome message
- Overall progress
- Current topic
- Quiz average
- Activity streak
- Session, quiz, and message counts
- Last activity

Use the landing page to:

- Start a new chat
- Open detailed progress

### 3. Start a chat session

Open the chat page and select `New` in the session sidebar. A new tutoring session is created and the tutor responds with an opening message.

Each chat belongs to one class, and a student needs a class to start a chat: a student who is in none sees "You're not in a class yet. Ask your school to add you to one." instead of the chat. The tutor draws on that class's curriculum only. A student in one class is put in it automatically. A student in several classes picks one from the **Class** list beside `New` before starting the chat; the choice cannot be changed afterwards, so start a new chat to ask about another class. If the class has no curriculum yet (or the teacher has switched all of it off), a notice above the conversation says "Your teacher hasn't added curriculum for this class yet." and the tutor answers from its own knowledge. A chat with no class (one from a class the student has since left, or started before classes existed) shows a different notice, "This chat isn't linked to a class, so the tutor is answering from general knowledge.", and searches no curriculum.

Students can:

- Ask questions
- Continue prior sessions from the sidebar
- Rename a session
- Delete a session

### 4. Work through tutor responses

The tutor is designed for guided learning rather than a single final answer workflow. Students should:

- Ask a question or describe a topic
- Read the tutor response
- Continue with follow-up questions
- Request additional explanation if needed

### 5. Take quizzes

When the tutor returns quiz content, the quiz appears as one card in the conversation. Students can:

- Answer multiple-choice questions. The tutor is asked for multiple choice only; if a quiz does include a short-answer question, it is marked correct only on an exact match with the stored answer, ignoring upper and lower case
- Skip the quiz. The card folds to a one-line "Quiz waiting" row with a Continue button, the choices are kept, no score is recorded and the chat is free to use again
- Check the answers. If some questions are blank the card says so once and offers "Check anyway"
- Come back to an unanswered quiz after reloading the page or opening the chat again
- See the result in the conversation: the card is replaced by the score ("You got 2 of 3"), each question with a "Correct" or "Not yet" badge, the student's answer and, for a miss, the correct answer. Each miss has a "Go over question N with the tutor" button, and "Keep going" and "Quiz me again" sit at the foot of the newest result. A result comes back the same way after a reload

Quiz results contribute to progress tracking.

### 6. Review progress

Students can open the detailed progress page to review:

- Overall completion
- Session history
- Quiz-related progress information
- A "By class" table with your chats, quizzes and quiz average in each class, and one more row for chats with no class
- Recent activity

The numbers at the top of the progress page, and the totals on the landing page, cover all of your classes together.

### 7. Reset password

If password reset is enabled in the deployment environment, students can use the password reset flow from the login area.

## Teacher Guide

### 1. Open the dashboard

Teachers are redirected to the dashboard after login. From there they can also try their class's tutor (see "Try your class's tutor" below).

### 2. Review students

In the Students section, teachers can:

- View students assigned to them
- Open chat history
- Open progress details

A teacher reads only the chats from their own classes: a teacher can open a chat, and it shows up in their lists, exports and progress page, only if it was started in one of their sections and the student is still in that section. A student's chats in another teacher's class, chats with no class, and chats from a class the student has left are not shown to the teacher. School admins and the district admin see all of a student's chats.

A student's progress page shows you numbers from those chats only: the quiz average, chats, quizzes, messages, Current Topic and the "By class" table all count just your own classes, not the student's work elsewhere.

### 3. See who may need a check-in

The Students section opens on "Your students". A summary line counts how many may need a check-in, and a "May need a check-in" panel has one card for each student and class that does, worst first. A card shows the quiz average, how many questions it is based on, when the student was last active, and links to read their chats or open their progress. The Students button in the side navigation shows the same count.

The table below lists each student once, with a badge for each of your classes they are in: "Needs support" (average below 50%), "Check in" (below 70%), "On track" (70% or more), "Not enough data yet" (fewer than 5 graded questions) or "No quizzes yet". It works class by class, so a student doing well in another teacher's class is not hidden or flagged by it. Each class needs at least 5 graded questions before it can flag a student. The labels come from quiz averages only, and quiz answer keys are AI-written and occasionally wrong, so read the chats before you decide.

If you are also an admin, the full list of every student you can see is below the roster.

### 4. Upload curriculum

Open the Libraries section of the dashboard and choose one of your sections. A section's library holds your own TXT, Markdown, JSON, PDF or DOCX documents, and shows the course's baseline documents, which you can switch on or off for your section. To replace a document, upload one with the same name and tick "Replace a file with the same name". An upload that is identical to a document already in the baseline or in your section is refused. The tutor in a section's chats searches the baseline documents you have left on, plus your section's own documents, and nothing else; switching a document on or off takes effect on the next message.

### 5. Export student chat data

Teachers can export chat history for students assigned to them in CSV or JSON format. The export holds only the chats from the teacher's own classes.

### 6. Try your class's tutor

You can chat with the tutor of a class you teach, to check that it stays on topic and uses that class's files. It answers as it would for a student in the class.

- On the dashboard, select **Try your class's tutor**. On a section's library page, select **Try this class's tutor** to open the chat with that class already chosen.
- If you teach more than one class, pick the class from the **Class** list beside `New` before you start the chat. The choice cannot be changed afterwards, so start a new chat to try another class.
- A banner on the chat page reminds you that this is a test chat.
- Test chats are private. Students, other teachers and school admins never see them, and they do not count toward any student's progress, flags, Chat History or exports.
- If you are taken off a class, your old test chat in it no longer searches the class's files, and you cannot start a new one there.
- A teacher with no class, and an admin who does not teach, are sent to the dashboard if they open the chat page.

## Admin Guide

Admins can perform most teacher actions plus:

- Create teacher, admin, and student accounts
- Delete accounts
- Edit student class data
- Assign or remove mentor relationships
- Manage each course's baseline library and any section's library
- Export data for any student

Admins who do not teach have no roster; it is for teachers, class by class. To check on a student, open their progress page from the Students section. An admin's progress page counts all of the student's chats, and its "By class" table shows each class and the chats with no class.

## Common Tasks

### Rename a session

Use the edit icon in the session list.

### Delete a session

Use the delete icon in the session list and confirm the action.

### Open a prior session

Select it from the session sidebar.

### Export chat history

Go to the dashboard, open Export Data, choose a student and format, then download the file.

## Tips for Effective Use

- Keep session titles meaningful if you want clearer progress history.
- Use quizzes to measure understanding, not just chat volume.
- Review progress regularly rather than waiting until a student shows up as needing a check-in.
- Keep curriculum uploads current and relevant to the subjects being taught.

## Current User-Facing Limits

- Password reset depends on deployment email configuration.
- Some lesson notes and resources shown in chat are placeholder content.
- Progress numbers and check-in labels are helpful summaries, not formal assessment records.
- The interface is optimized for the current prototype workflow rather than district-scale administration.
