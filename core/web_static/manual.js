/* 站内使用说明交互：章节快捷定位、URL hash 透传与打印触发 */
(() => {
  "use strict";

  const frame = document.getElementById("manual-frame");
  const sectionSelect = document.getElementById("manual-section");
  const printBtn = document.getElementById("manual-print");

  /** 滚动 iframe 至指定章节锚点。 */
  function jumpToSection(sectionId) {
    if (!frame || !sectionId) return;
    try {
      const doc = frame.contentDocument;
      const target = doc && doc.getElementById(sectionId);
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
    } catch (_) {
      // 同源读取异常时退化为 hash 定位
    }
    frame.src = "/manual-raw#" + encodeURIComponent(sectionId);
  }

  sectionSelect?.addEventListener("change", () => {
    jumpToSection(sectionSelect.value);
  });

  printBtn?.addEventListener("click", () => {
    try {
      frame?.contentWindow?.focus();
      frame?.contentWindow?.print();
    } catch (_) {
      window.open("/manual-raw", "_blank", "noopener");
    }
  });

  frame?.addEventListener("load", () => {
    const hash = (location.hash || "").replace(/^#/, "");
    if (!hash) return;
    if (sectionSelect && Array.from(sectionSelect.options).some((o) => o.value === hash)) {
      sectionSelect.value = hash;
    }
    jumpToSection(hash);
  });
})();
