import type { SiteConfig } from './catalog.js';
import { menuIndex, projectMenuModel, projectUrl } from './project-navigation.js';

let menuBound = false;
let menuItems: HTMLButtonElement[] = [];
let menuProjects: { name: string }[] = [];
let menuCurrent: string | null = null;

export function setupProjectMenu(site: SiteConfig, guard: () => Promise<boolean>, go = (url: string) => location.assign(url)): void {
  const button = document.getElementById('brand') as HTMLButtonElement;
  const menu = document.getElementById('projectMenu')!;
  const projects = site.projects || [];
  const current = site.startPage ? null : site.project || null;
  menuProjects = projects;
  menuCurrent = current;
  const title = projects.find(p => p.name === current)?.title || site.siteTitle || 'WebDocs';
  if (site.brand?.logoUrl) {
    button.classList.add('has-logo');
    const img = document.createElement('img');
    img.className = 'brand-logo';
    img.src = site.brand.logoUrl;
    img.alt = site.brand.logoAlt || title;
    const label = document.createElement('span');
    label.className = 'brand-label';
    label.textContent = title;
    button.replaceChildren(img, label);
  } else {
    button.classList.remove('has-logo');
    button.textContent = title;
  }
  button.title = title + ' — switch project';
  button.setAttribute('aria-label', title + ' — switch project');
  const close = (restore = true) => {
    menu.hidden = true;
    button.setAttribute('aria-expanded', 'false');
    if (restore) button.focus();
  };
  menu.textContent = '';
  menuItems = projectMenuModel(projects, current).map(entry => {
    const item = document.createElement('button');
    item.type = 'button'; item.tabIndex = -1;
    item.setAttribute('role', 'menuitem');
    item.textContent = entry.label;
    if (entry.current) {
      item.setAttribute('aria-current', 'true');
      const mark = document.createElement('span');
      mark.className = 'project-current'; mark.textContent = 'Current';
      item.appendChild(mark);
    }
    item.addEventListener('click', async () => {
      close();
      if (await guard()) go(projectUrl(location.href, entry.project, site.legacy, projects.length));
      else button.focus();
    });
    menu.appendChild(item);
    return item;
  });
  if (menuBound && button.dataset.wdProjectMenuBound === '1') return;
  menuBound = true;
  button.dataset.wdProjectMenuBound = '1';
  const open = (last = false) => {
    menu.hidden = false; button.setAttribute('aria-expanded', 'true');
    menuItems[last ? menuItems.length - 1 : Math.max(0, menuProjects.findIndex(p => p.name === menuCurrent))]?.focus();
  };
  button.addEventListener('click', () => menu.hidden ? open() : close());
  button.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault(); open(event.key === 'ArrowUp');
    } else if (event.key === 'Escape') close();
  });
  menu.addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); }
    else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      menuItems[menuIndex(event.key, menuItems.indexOf(document.activeElement as HTMLButtonElement), menuItems.length)]?.focus();
    } else if (event.key === 'Tab') close(false);
  });
  document.addEventListener('click', event => {
    if (!menu.hidden && !menu.contains(event.target as Node) && !button.contains(event.target as Node)) close(false);
  });
  document.addEventListener('focusin', event => {
    if (!menu.hidden && !menu.contains(event.target as Node) && event.target !== button) close(false);
  });
}
