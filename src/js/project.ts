// Project identity is in the page URL, so separate tabs remain independent.
let activeProject: string | null = null;
export function setActiveProject(name: string | null): void { activeProject = name; }
export function projectUrl(input: string): string {
  const url = new URL(input, location.origin);
  if (activeProject) url.searchParams.set('project', activeProject);
  return url.pathname + url.search;
}
export function projectFetch(input: string, init?: RequestInit): Promise<Response> {
  return fetch(projectUrl(input), init);
}
