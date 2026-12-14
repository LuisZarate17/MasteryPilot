// The quiz card's heading. The tutor names the topic of a quiz in a "title"
// field beside "test"; it is model text, so it is only ever shown as text. A
// quiz with no usable title is headed by its size instead.

var QUIZ_TITLE_MAX = 80;

// The title in a parsed quiz payload, as one short plain line, or "".
function quizTitleOf(parsed) {
  if (!parsed || typeof parsed !== "object" || typeof parsed.title !== "string") return "";
  return parsed.title.replace(/\s+/g, " ").trim().slice(0, QUIZ_TITLE_MAX).trim();
}

// What the card is headed: the title, or "Quick quiz · 3 questions".
function quizHeading(title, questionCount) {
  if (typeof title === "string" && title.trim()) return title.trim();
  var n = Number(questionCount) || 0;
  return "Quick quiz · " + n + (n === 1 ? " question" : " questions");
}

// --- Resume, counts and the blank-question line (pure, so Node can test them) ---

function quizOptionLetter(i) {
  return String.fromCharCode(65 + (i % 26));
}

function quizCountText(answered, total) {
  return answered + " of " + total + " answered";
}

// The line shown before checking a quiz with blank questions. Numbers are 1-based.
function quizBlankPrompt(numbers) {
  var n = numbers.length;
  if (n === 0) return "";
  if (n === 1) return "Question " + numbers[0] + " is blank. Check anyway?";
  if (n > 3) return n + " questions are blank. Check anyway?";
  return "Questions " + numbers.slice(0, -1).join(", ") + " and " + numbers[n - 1] +
    " are blank. Check anyway?";
}

// The server's attempt for a quiz id, or null. A message carries the id of the
// quiz it is (quiz_id), so nothing is paired by position.
function quizAttemptFor(quizId, attempts) {
  if (!quizId || !Array.isArray(attempts)) return null;
  for (var i = 0; i < attempts.length; i++) {
    if (attempts[i] && attempts[i].quiz_id === quizId) return attempts[i];
  }
  return null;
}

// Which quiz message in a chat's history is still waiting to be answered, so a
// reload can put its card back. quizIds has one entry per quiz-shaped message,
// oldest first: the message's quiz_id, or null when the server found no quiz it
// belongs to; attempts is the server's quiz_attempts list. Returns an index into
// quizIds, or -1 when the quiz is not provably the live one. The newest message
// that belongs to a quiz is the only candidate. "Active" is what the server
// will still grade: a quiz that a newer one replaced has no answer either but is
// marked "submitted", and answering it could only be graded against the wrong
// quiz.
function quizResumeTarget(quizIds, attempts) {
  if (!Array.isArray(quizIds)) return -1;
  for (var i = quizIds.length - 1; i >= 0; i--) {
    if (!quizIds[i]) continue;
    var a = quizAttemptFor(quizIds[i], attempts);
    return a && a.status === "active" && !a.has_submission ? i : -1;
  }
  return -1;
}

// --- The card ---

var quizCardSeq = 0;

// The questions of a parsed quiz: its object-valued entries. The card, the
// resume check and the announcement all count this way.
function quizQuestionCount(quizObj) {
  return Object.keys(quizObj).filter(function (qid) {
    return quizObj[qid] && typeof quizObj[qid] === "object";
  }).length;
}

function quizEl(tag, className, text) {
  var el = document.createElement(tag);
  if (className) el.className = className;
  if (text) el.textContent = text;
  return el;
}

function quizAnswered(inputs) {
  return inputs.some(function (input) {
    return input.type === "radio" ? !!input.checked : String(input.value || "").trim() !== "";
  });
}

// Builds the inline quiz card: a form with a fieldset and legend per question,
// real radios under the lettered rows, a count, "Skip this quiz" and "Check my
// answers". deps: renderInline(text) -> sanitised HTML for question and option
// text, onSubmit(), onFoldChange(folded). Question and option text is model
// text: only ever set through renderInline, the qid only through setAttribute
// and the heading only as text. Returns the form plus what the page drives.
function buildQuizCard(quizObj, title, deps) {
  var uid = ++quizCardSeq;
  var entries = Object.keys(quizObj).filter(function (qid) {
    return quizObj[qid] && typeof quizObj[qid] === "object";
  });
  var heading = quizHeading(title, entries.length);
  var n = entries.length;

  var form = quizEl("form", "quiz-card");
  form.setAttribute("aria-labelledby", "quizHeading" + uid);
  // The log announces additions; a whole quiz read out at once is noise. The
  // page announces one short line instead.
  form.setAttribute("aria-live", "off");
  form.setAttribute("novalidate", "");

  var head = quizEl("div", "quiz-card__head");
  var h2 = quizEl("h2", "", heading);
  h2.id = "quizHeading" + uid;
  head.appendChild(h2);
  head.appendChild(quizEl("p", "", n + (n === 1 ? " question" : " questions") +
    ". Take your time. Nothing is timed."));
  form.appendChild(head);

  var body = quizEl("div", "quiz-card__body");
  var groups = [];
  entries.forEach(function (qid, idx) {
    var qdata = quizObj[qid];
    var inputs = [];
    var fieldset = quizEl("fieldset", "quiz-q");
    var legend = quizEl("legend");
    legend.appendChild(quizEl("span", "quiz-q__n", "Question " + (idx + 1)));
    var text = quizEl("span", "quiz-q__text");
    text.innerHTML = deps.renderInline(String(qdata.question || ""));
    legend.appendChild(text);
    fieldset.appendChild(legend);

    if (qdata.type === "multiple-choice" && Array.isArray(qdata.answers)) {
      var opts = quizEl("div", "quiz-opts");
      qdata.answers.forEach(function (ans, i) {
        var label = quizEl("label", "quiz-opt");
        var input = quizEl("input");
        input.type = "radio";
        input.setAttribute("name", qid);
        input.value = String(i + 1);
        var key = quizEl("span", "quiz-opt__key", quizOptionLetter(i));
        key.setAttribute("aria-hidden", "true");
        var label_text = quizEl("span", "quiz-opt__text");
        label_text.innerHTML = deps.renderInline(String(ans == null ? "" : ans));
        label.appendChild(input);
        label.appendChild(key);
        label.appendChild(label_text);
        opts.appendChild(label);
        inputs.push(input);
      });
      fieldset.appendChild(opts);
    } else if (qdata.type === "short-answer") {
      var box = quizEl("input", "quiz-text");
      box.type = "text";
      box.setAttribute("name", qid);
      box.setAttribute("autocomplete", "off");
      fieldset.appendChild(box);
      inputs.push(box);
    }
    groups.push(inputs);
    body.appendChild(fieldset);
  });
  form.appendChild(body);

  var foot = quizEl("div", "quiz-card__foot");
  var count = quizEl("p", "quiz-count");
  count.setAttribute("role", "status");
  var pipBox = quizEl("span", "quiz-pips");
  pipBox.setAttribute("aria-hidden", "true");
  // A pip only for a question that can be answered, to match the count text.
  var pips = groups.map(function (g) {
    if (g.length === 0) return null;
    var pip = quizEl("i");
    pipBox.appendChild(pip);
    return pip;
  });
  var countText = quizEl("span");
  count.appendChild(pipBox);
  count.appendChild(countText);
  var actions = quizEl("div", "quiz-actions");
  var skip = quizEl("button", "quiz-btn quiz-btn--quiet", "Skip this quiz");
  skip.type = "button";
  var check = quizEl("button", "quiz-btn quiz-btn--primary", "Check my answers");
  check.type = "submit";
  actions.appendChild(skip);
  actions.appendChild(check);
  var note = quizEl("p", "quiz-note");
  note.setAttribute("role", "status");
  foot.appendChild(count);
  foot.appendChild(actions);
  foot.appendChild(note);
  form.appendChild(foot);

  var waiting = quizEl("div", "quiz-card__waiting");
  waiting.appendChild(quizEl("span", "", "Quiz waiting ·"));
  var cont = quizEl("button", "quiz-btn quiz-btn--quiet", "Continue");
  cont.type = "button";
  cont.setAttribute("aria-label", "Continue quiz: " + heading);
  waiting.appendChild(cont);
  form.appendChild(waiting);

  var folded = false;
  var confirmed = false;
  var answerable = groups.filter(function (g) { return g.length > 0; }).length;

  function refresh() {
    var done = 0;
    groups.forEach(function (g, i) {
      var on = g.length > 0 && quizAnswered(g);
      if (pips[i]) pips[i].className = on ? "on" : "";
      if (on) done++;
    });
    countText.textContent = quizCountText(done, answerable);
    // Any change clears a pending "Check anyway?" so it is judged afresh.
    confirmed = false;
    note.textContent = "";
    check.textContent = "Check my answers";
  }
  form.addEventListener("change", refresh);
  form.addEventListener("input", refresh);
  refresh();

  function setFolded(value) {
    folded = !!value;
    if (folded) form.setAttribute("data-folded", "");
    else form.removeAttribute("data-folded");
    if (deps.onFoldChange) deps.onFoldChange(folded);
    // The button that was clicked is hidden now, so focus goes to its twin.
    if (folded) cont.focus();
    else api.focusFirst();
  }
  skip.addEventListener("click", function () { setFolded(true); });
  cont.addEventListener("click", function () { setFolded(false); });
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    deps.onSubmit();
  });

  var api = {
    form: form,
    isFolded: function () { return folded; },
    isBusy: function () { return check.disabled; },
    setFolded: setFolded,
    // Says something in the card's status line, until the next answer changes.
    say: function (text) { note.textContent = text; },
    // Every field's value, in question order, as the grader is sent them.
    entries: function () { return Array.from(new FormData(form).entries()); },
    setBusy: function (busy) {
      check.disabled = busy;
      skip.disabled = busy;
      form.setAttribute("aria-busy", busy ? "true" : "false");
    },
    focusFirst: function () {
      var first = groups.reduce(function (found, g) { return found || g[0]; }, null);
      if (first && first.focus) first.focus({ preventScroll: true });
    },
    // True when the click should stop: nothing is answered yet, or some
    // questions are blank and the student has not said "anyway".
    holdForBlanks: function () {
      var blank = [];
      groups.forEach(function (g, i) {
        if (g.length > 0 && !quizAnswered(g)) blank.push(i + 1);
      });
      if (answerable > 0 && blank.length === answerable) {
        note.textContent = "Answer at least one question first.";
        return true;
      }
      if (blank.length > 0 && !confirmed) {
        confirmed = true;
        note.textContent = quizBlankPrompt(blank);
        check.textContent = "Check anyway";
        return true;
      }
      return false;
    },
  };
  return api;
}

// --- The result card (replaces the card once it is graded, and comes back on reload) ---

var QUIZ_GO_OVER_ANSWER_MAX = 300;

// How many questions were right, from the server's per-question rows.
function quizScore(items) {
  var rows = Array.isArray(items) ? items : [];
  var correct = rows.filter(function (it) { return it && it.is_correct === true; }).length;
  return { correct: correct, total: rows.length };
}

// One of three fixed lines under the score. It says nothing about the student.
function quizScoreLine(correct, total) {
  if (total > 0 && correct === total) return "Every answer was right.";
  if (correct === 0) return "None were right this time. Pick one and go over it with the tutor.";
  return "Some are right. The ones marked Not yet are worth another look.";
}

// What "Go over question N" sends. The model is not told the quiz result, so
// the student's own answer has to be in the text. number is 1-based.
function quizGoOverText(number, answer) {
  var a = String(answer == null ? "" : answer).trim().slice(0, QUIZ_GO_OVER_ANSWER_MAX);
  return "Can we go over question " + number + "? " +
    (a ? "I answered " + a + "." : "I left it blank.");
}

// The graded rows lined up with the quiz's questions, in question order, or
// null when they do not line up (a different count, or a question with no row).
// What is checked is the question count and that every question has a row with
// its qid. It is a last guard, not the pairing: which attempt belongs to a
// message is decided by quiz_id (qids are q1, q2, ... in every quiz).
function quizResultRows(quizObj, items) {
  if (!quizObj || !Array.isArray(items)) return null;
  var qids = Object.keys(quizObj).filter(function (qid) {
    return quizObj[qid] && typeof quizObj[qid] === "object";
  });
  if (qids.length === 0 || items.length !== qids.length) return null;
  var rows = [];
  for (var i = 0; i < qids.length; i++) {
    var item = items.find(function (it) { return it && it.qid === qids[i]; });
    if (!item) return null;
    rows.push({ qid: qids[i], qdata: quizObj[qids[i]], item: item });
  }
  return rows;
}

var QUIZ_TICK = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';
var QUIZ_RETRY = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12a8 8 0 1 0 2.5-5.8"/><path d="M4 4v4.5h4.5"/></svg>';

// Builds the graded result card: the score, each question with its badge and
// answers, and (the newest card only, see the stylesheet) the footer actions.
// deps: renderInline(text) -> sanitised HTML for model text; onGoOver(text),
// onKeepGoing() and onAnother() each return "" when done or a short line saying
// why not, which the card shows. Returns null when the rows do not line up.
// Model text is only ever set through renderInline or as text; a typed
// short-answer is text. Returns { el, heading (the score line), focusHeading }.
function buildQuizResult(quizObj, items, deps) {
  var rows = quizResultRows(quizObj, items);
  if (!rows) return null;
  var uid = ++quizCardSeq;
  var score = quizScore(rows.map(function (r) { return r.item; }));

  var el = quizEl("section", "quiz-card quiz-result");
  el.setAttribute("aria-labelledby", "quizResult" + uid);
  // The log announces additions; the whole card read out would repeat the score
  // that focus on the heading already says.
  el.setAttribute("aria-live", "off");

  var top = quizEl("div", "quiz-result__top");
  var badge = quizEl("div", "quiz-result__score");
  badge.setAttribute("aria-hidden", "true");
  badge.appendChild(document.createTextNode(String(score.correct)));
  badge.appendChild(quizEl("small", "", "of " + score.total));
  top.appendChild(badge);
  var words = quizEl("div");
  var h2 = quizEl("h2", "", "You got " + score.correct + " of " + score.total);
  h2.id = "quizResult" + uid;
  h2.setAttribute("tabindex", "-1");
  words.appendChild(h2);
  words.appendChild(quizEl("p", "", quizScoreLine(score.correct, score.total)));
  top.appendChild(words);
  el.appendChild(top);

  // Each action says why it did nothing in a status line beside its own button.
  function statusLine() {
    var p = quizEl("p", "quiz-note");
    p.setAttribute("role", "status");
    return p;
  }
  function run(action, arg, line) {
    line.textContent = action(arg) || "";
  }

  rows.forEach(function (row, idx) {
    var right = row.item.is_correct === true;
    var n = idx + 1;
    var box = quizEl("div", "quiz-r" + (right ? "" : " quiz-r--retry"));
    var head = quizEl("div", "quiz-r__head");
    var q = quizEl("p", "quiz-r__q");
    q.appendChild(quizEl("span", "quiz-r__n", "Question " + n));
    var text = quizEl("span", "");
    text.innerHTML = deps.renderInline(String(row.qdata.question || ""));
    q.appendChild(text);
    head.appendChild(q);
    var tag = quizEl("span", "quiz-badge " + (right ? "quiz-badge--ok" : "quiz-badge--retry"));
    tag.innerHTML = right ? QUIZ_TICK : QUIZ_RETRY;
    tag.appendChild(document.createTextNode(right ? "Correct" : "Not yet"));
    head.appendChild(tag);
    box.appendChild(head);

    var choice = row.qdata.type === "multiple-choice";
    var answer = String(row.item.student_answer == null ? "" : row.item.student_answer);
    var dl = quizEl("dl", "quiz-ans");
    function line(label, value, bold) {
      var d = quizEl("div");
      d.appendChild(quizEl("dt", "", label));
      var dd = quizEl("dd", bold ? "quiz-ans__key" : "");
      if (choice) dd.innerHTML = deps.renderInline(value);
      else dd.textContent = value;
      d.appendChild(dd);
      dl.appendChild(d);
    }
    line("Your answer", answer.trim() ? answer : "No answer", false);
    if (!right) line("Correct answer", String(row.item.correct_answer == null ? "" : row.item.correct_answer), true);
    box.appendChild(dl);

    if (!right) {
      var go = quizEl("button", "quiz-btn quiz-btn--small", "Go over question " + n + " with the tutor");
      go.type = "button";
      var goNote = statusLine();
      go.addEventListener("click", function () { run(deps.onGoOver, quizGoOverText(n, answer), goNote); });
      box.appendChild(go);
      box.appendChild(goNote);
    }
    el.appendChild(box);
  });

  var foot = quizEl("div", "quiz-result__foot");
  var actions = quizEl("div", "quiz-actions");
  var footNote = statusLine();
  var keep = quizEl("button", "quiz-btn quiz-btn--primary", "Keep going");
  keep.type = "button";
  keep.addEventListener("click", function () { run(deps.onKeepGoing, null, footNote); });
  var again = quizEl("button", "quiz-btn", "Quiz me again");
  again.type = "button";
  again.addEventListener("click", function () { run(deps.onAnother, null, footNote); });
  actions.appendChild(keep);
  actions.appendChild(again);
  foot.appendChild(actions);
  foot.appendChild(footNote);
  foot.appendChild(quizEl("p", "quiz-result__caveat",
    "Quizzes are written by the AI tutor and can occasionally have a wrong answer key. " +
    "If a marked answer looks wrong to you, ask your teacher."));
  el.appendChild(foot);

  return { el: el, heading: h2.textContent, focusHeading: function () { h2.focus(); } };
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    quizTitleOf, quizHeading, quizOptionLetter, quizCountText, quizBlankPrompt,
    quizResumeTarget, quizAttemptFor, quizQuestionCount, buildQuizCard,
    quizScore, quizScoreLine, quizGoOverText, quizResultRows, buildQuizResult,
  };
}
