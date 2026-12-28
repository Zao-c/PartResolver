import { Table, type TableProps } from "antd";

// Keep Ant's pagination, row keys and data rendering. Narrow screens use
// the column title alongside each value, even when columns are conditional.
export function FieldTable<T extends object>({ columns, className, ...props }: TableProps<T>) {
  return <Table<T> {...props} className={["field-table", className].filter(Boolean).join(" ")}
    columns={columns?.map(column => ({
      ...column,
      onCell: (row: T, index?: number) => ({
        ...column.onCell?.(row, index),
        "data-field": typeof column.title === "string" ? column.title : undefined,
      }),
    }))} />;
}
