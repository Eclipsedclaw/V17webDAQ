// Before the first paint: the theme this browser chose (no flash of the other theme).
(function () {
  try {
    var t = localStorage.getItem("v17.theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
    var l = localStorage.getItem("v17.lang");
    if (l === "zh") document.documentElement.setAttribute("lang", "zh-CN");
    else if (l === "ja") document.documentElement.setAttribute("lang", "ja");
  } catch (e) { /* storage may be off: the system theme then */ }
})();
