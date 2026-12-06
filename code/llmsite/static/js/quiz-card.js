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

if (typeof module !== "undefined" && module.exports) {
  module.exports = { quizTitleOf, quizHeading };
}
