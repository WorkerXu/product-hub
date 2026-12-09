import { registerTranslations } from "@/i18n";
import { DESKTOP_SHELL_EN_US } from "./shell";
import { DESKTOP_APP_EN_US } from "./app";
import { DESKTOP_SETTINGS_EN_US } from "./settings";
import { DESKTOP_DATA_EN_US } from "./dataCenter";
import { DESKTOP_PROXY_SCHEDULE_EN_US } from "./proxySchedule";

registerTranslations("en-US", {
  ...DESKTOP_SHELL_EN_US,
  ...DESKTOP_APP_EN_US,
  ...DESKTOP_SETTINGS_EN_US,
  ...DESKTOP_DATA_EN_US,
  ...DESKTOP_PROXY_SCHEDULE_EN_US,
});
