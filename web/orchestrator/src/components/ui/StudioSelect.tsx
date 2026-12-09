import { Select, type SelectProps } from "@arco-design/web-react";

export const StudioSelect = Object.assign(
  function StudioSelect({ renderFormat, ...props }: SelectProps) {
    return <Select {...props} renderFormat={(option, value) => {
      const label = renderFormat
        ? renderFormat(option, value)
        : option?.children ?? (typeof value === "object" ? value.label : value);
      return typeof label === "string" || typeof label === "number"
        ? <span className="studio-select-value" data-tooltip-select-value data-tooltip={String(label)}>{label}</span>
        : label;
    }} />;
  },
  { Option: Select.Option, OptGroup: Select.OptGroup },
);
