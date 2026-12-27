/* ==========================================================================
   AeroFlow Dispatch Studio v4.1 — Floating Industrial Context Menu
   ========================================================================== */

export interface ContextMenuItem {
  label: string;
  shortcut?: string;
  danger?: boolean;
  dividerBefore?: boolean;
  onSelect: () => void;
}

let activeMenu: HTMLDivElement | null = null;

export function closeContextMenu(): void {
  if (activeMenu) {
    activeMenu.remove();
    activeMenu = null;
  }
}

export function showContextMenu(clientX: number, clientY: number, items: ContextMenuItem[]): void {
  closeContextMenu();
  if (items.length === 0) return;

  const menu = document.createElement("div");
  menu.className = "ctx-menu";
  menu.setAttribute("role", "menu");

  for (const item of items) {
    if (item.dividerBefore) {
      const hr = document.createElement("div");
      hr.className = "ctx-sep";
      menu.appendChild(hr);
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `ctx-item${item.danger ? " is-danger" : ""}`;
    btn.setAttribute("role", "menuitem");

    const lbl = document.createElement("span");
    lbl.textContent = item.label;
    btn.appendChild(lbl);

    if (item.shortcut) {
      const sc = document.createElement("span");
      sc.className = "ctx-key";
      sc.textContent = item.shortcut;
      btn.appendChild(sc);
    }

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      closeContextMenu();
      item.onSelect();
    });
    menu.appendChild(btn);
  }

  document.body.appendChild(menu);
  activeMenu = menu;

  // Clamp cleanly inside viewport bounds
  const rect = menu.getBoundingClientRect();
  const x = Math.min(clientX, Math.max(8, window.innerWidth - rect.width - 10));
  const y = Math.min(clientY, Math.max(8, window.innerHeight - rect.height - 10));
  menu.style.left = `${x}px`;
  menu.style.top = `${y}px`;
}

// Global dismiss listeners registered once
if (typeof window !== "undefined") {
  window.addEventListener("mousedown", (e) => {
    if (activeMenu && !activeMenu.contains(e.target as Node)) {
      closeContextMenu();
    }
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeContextMenu();
  });
  window.addEventListener("blur", closeContextMenu);
}
