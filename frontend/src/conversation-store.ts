export const conversationKey = (principal: string) => "pr-conversations:" + principal;
export function readSessions<T extends {id:string;title:string}>(key:string): T[] {
  try {
    const items = JSON.parse(sessionStorage.getItem(key) || "[]");
    return Array.isArray(items) ? items.filter(item=>typeof item?.id==="string" && typeof item.title==="string" && Array.isArray(item.turns)) : [];
  } catch { return []; }
}
