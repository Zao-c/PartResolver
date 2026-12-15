import { Tag } from "antd";

type StatusStyle = [label: string, color: string];
export const requestStatuses: Record<string, StatusStyle> = {
  DRAFT: ["待审批", "gold"],
  APPROVED: ["已审批", "blue"],
  DELIVERED: ["已送达", "green"],
  BLOCKED: ["已阻断", "red"],
  WITHDRAWN: ["已撤回", "default"],
  REJECTED: ["已驳回", "volcano"],
};

const stockStatuses: Record<string, StatusStyle> = {
  available: ["库存够用", "green"],
  insufficient: ["库存不足", "orange"],
  unknown_stock: ["库存待确认", "gold"],
};

function styleFor(styles: Record<string, StatusStyle>, value: string): StatusStyle {
  return Object.hasOwn(styles, value) ? styles[value] : [value || "待核对", "default"];
}

export function requestStatusLabel(value: string) {
  return styleFor(requestStatuses, value)[0];
}

export function RequestStatusTag({ value }: { value: string }) {
  const [label, color] = styleFor(requestStatuses, value);
  return <Tag color={color}>{label}</Tag>;
}

export function StockStatusTag({ value }: { value: string }) {
  const [label, color] = styleFor(stockStatuses, value);
  return <Tag color={color}>{label}</Tag>;
}
