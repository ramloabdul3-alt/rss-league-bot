import React, { useEffect, useState } from "https://esm.sh/react@18.3.1";
import { createRoot } from "https://esm.sh/react-dom@18.3.1/client?deps=react@18.3.1";

const h = React.createElement;
const groups = [
  { label: "GENERAL", items: [{ id: "overview", label: "Overview", mark: "OV" }] },
  { label: "SECURITY & AUTOMOD", items: [
    { id: "automod", label: "Auto Moderation", mark: "AM" },
    { id: "spam", label: "Spam protection", mark: "SP" },
    { id: "links", label: "Link protection", mark: "LK" },
    { id: "other", label: "Security settings", mark: "SH" }
  ]},
  { label: "MODERATION & TOOLS", items: [
    { id: "moderation", label: "Moderation", mark: "MD" },
    { id: "messages", label: "Message Builder", mark: "MS" },
    { id: "tickets", label: "Tickets", mark: "TK" },
    { id: "staff", label: "Staff roles", mark: "ST" }
  ]},
  { label: "MONITORING", items: [{ id: "activity", label: "Activity logs", mark: "LG" }] }
];

function SettingsNavigation() {
  const [active, setActive] = useState("overview");
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    const sync = event => {
      const page = event.detail && event.detail.page;
      if (page) setActive(page);
    };
    window.addEventListener("rss:settings-page-rendered", sync);
    return () => window.removeEventListener("rss:settings-page-rendered", sync);
  }, []);

  function selectPage(page) {
    setActive(page);
    setExpanded(false);
    const sidebar = document.getElementById("settingsSidebar");
    if (sidebar) sidebar.classList.remove("mobile-open");
    window.dispatchEvent(new CustomEvent("rss:settings-page-change", { detail: { page } }));
  }

  return h(React.Fragment, null,
    h("button", {
      type: "button",
      className: "react-nav-mobile-toggle",
      "aria-expanded": expanded,
      onClick: () => {
        const next = !expanded;
        setExpanded(next);
        const sidebar = document.getElementById("settingsSidebar");
        if (sidebar) sidebar.classList.toggle("mobile-open", next);
      }
    }, h("span", null, "SERVER NAVIGATION"), h("span", { "aria-hidden": "true" }, expanded ? "−" : "+")),
    h("nav", { className: "react-settings-nav", "aria-label": "Server settings" },
      groups.map(group => h("div", { className: "react-nav-group", key: group.label },
        h("span", { className: "react-nav-label" }, group.label),
        group.items.map(item => h("button", {
          type: "button",
          key: item.id,
          className: "react-nav-button" + (active === item.id ? " active" : ""),
          "aria-current": active === item.id ? "page" : undefined,
          onClick: () => selectPage(item.id)
        },
          h("span", { className: "react-nav-icon", "aria-hidden": "true" }, item.mark),
          h("span", null, item.label)
        ))
      ))
    )
  );
}

const mount = document.getElementById("serverDashboardReactRoot");
if (mount) createRoot(mount).render(h(SettingsNavigation));
