import type { ParseKeys } from "i18next";
import { BookOpen, SlidersHorizontal } from "lucide-react";
import { Fragment, useEffect, useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import {
  clearRecommendedGateway,
  createTestPayment,
  getTestPaymentStatus,
  setGatewayActive,
  setGatewayMarkups,
  setRecommendedGateway,
  updateGatewayChannels,
  updateGatewaySettings,
  type Gateway,
  type GatewayChannels,
  type GatewayFieldSpec,
  type GatewayMarkup,
  type PaymentGatewayType,
  type PaymentMethodKind,
  type TestPaymentChannel,
  type TestPaymentStatus,
} from "@entities/gateways/api";
import { usePermissions } from "@entities/user/use-current-user";
import { getErrorMessage } from "@shared/api/http";
import { allValues } from "@shared/lib/all-values";
import { currencySymbol } from "@shared/lib/format";
import { isHttpsUrl } from "@shared/lib/external-links";
import { toast } from "@shared/lib/toast";
import { Button } from "@shared/ui/Button";
import { Collapse } from "@shared/ui/Collapse";
import { FieldHint } from "@shared/ui/FieldHint";
import { Field } from "@shared/ui/glass/Field";
import { CopyInput, Input, PasswordInput } from "@shared/ui/glass/Input";
import { Row } from "@shared/ui/glass/Row";
import { Switch } from "@shared/ui/glass/Switch";
import { LabeledDivider } from "@shared/ui/LabeledDivider";
import { Pressable } from "@shared/ui/Pressable";
import { SaveFooter } from "@shared/ui/SaveFooter";
import { SelectDropdown } from "@shared/ui/SelectDropdown";

import { ChannelTiles } from "./ChannelTiles";
import { GATEWAY_DOCS_URLS } from "./docs-links";
import { GATEWAY_LOGOS, METHOD_LOGOS } from "./logos";
import { inputModeFor, isAmountValid, sanitizeFieldValue } from "./field-input";
import { MarkupFields, parseMarkup, type MarkupKey } from "./MarkupFields";
import { OrderedChoicesField } from "./OrderedChoicesField";
import { PaygateGuideDialog } from "./PaygateGuideDialog";

const CURRENCY_HINT_GATEWAYS = new Set([
  "CRYPTOMUS",
  "HELEKET",
  "CRYPTOPAY",
  "WATA",
  "VALUTIX",
  "RIOPAY",
  "SEVERPAY",
  "CLOUDPAYMENTS",
  "PAYPALYCH",
  "CISPAY",
  "PAY_2328",
]);

const API_URL_HINT_GATEWAYS = new Set(["HELEKET"]);

const TEST_PAYMENT_POLL_MS = 3000;

const PAYMENT_METHOD_KINDS = allValues<PaymentMethodKind>()(["SBP", "BANK_CARD", "SBERPAY", "TPAY", "ALFA_PAY", "YOO_MONEY"]);

interface GatewaySettingsCardProps {
  gateway: Gateway;
  fields: GatewayFieldSpec[];
  webhookUrl: string | null;
  // the gateway holding the shop's one recommended method, if another one
  recommendedElsewhere: PaymentGatewayType | null;
  onChanged: (gateway: Gateway) => void;
  // recommending one gateway takes the mark off another
  onListChanged: (gateways: Gateway[]) => void;
  // the shop's payment method markups; null: not the admin's to see
  markups: GatewayMarkup[] | null;
  onMarkupsChanged: (markups: GatewayMarkup[]) => void;
  dragHandle?: ReactNode;
  // a grab on any row folds this one for good: a fold-out row would push the others by its full height
  folded?: boolean;
}

interface RecommendedDraft {
  on: boolean;
  method: PaymentMethodKind | null;
}

export function GatewaySettingsCard({
  gateway,
  fields,
  webhookUrl,
  recommendedElsewhere,
  onChanged,
  onListChanged,
  markups,
  onMarkupsChanged,
  dragHandle,
  folded = false,
}: GatewaySettingsCardProps) {
  const { t, i18n } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  if (folded && isOpen) setIsOpen(false);
  const [values, setValues] = useState<Record<string, string>>({});
  // an ordered list's switch, until saved; by default on while the list holds anything
  const [listsShown, setListsShown] = useState<Record<string, boolean>>({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isToggling, setIsToggling] = useState(false);
  const [channelsDraft, setChannelsDraft] = useState<GatewayChannels>({});
  // null: as saved
  const [recommendedDraft, setRecommendedDraft] = useState<RecommendedDraft | null>(null);
  const [markupDraft, setMarkupDraft] = useState<Partial<Record<MarkupKey, string>>>({});
  // null: as saved, on while the gateway has any markup
  const [markupOnDraft, setMarkupOnDraft] = useState<boolean | null>(null);
  const [isTesting, setIsTesting] = useState(false);
  const [testOrderId, setTestOrderId] = useState<number | null>(null);
  const [testStatus, setTestStatus] = useState<TestPaymentStatus | null>(null);
  // null: the full payment page
  const [testMethod, setTestMethod] = useState<PaymentMethodKind | null>(null);

  const label = t(`settings.gateways.types.${gateway.type}` as ParseKeys);
  // channels wait for Save too; the tiles and warnings show the draft
  const draftGateway = { ...gateway, ...channelsDraft };
  const fieldByKey = new Map(fields.map((field) => [field.key, field]));
  // switches come back in flags, the rest in values
  const stored = (key: string) =>
    fieldByKey.get(key)?.kind === "boolean" ? String(gateway.flags[key] ?? false) : (gateway.values[key] ?? "");
  // what the form shows: the draft over what is stored
  const current = (key: string) => values[key] ?? stored(key);
  const isShown = (field: GatewayFieldSpec) =>
    field.hidden_when === null || current(field.hidden_when.field) !== field.hidden_when.value;
  const flagFields = fields.filter((field) => field.kind === "boolean" && field.group === null && isShown(field));
  const valueFields = fields.filter(
    (field) => field.kind !== "boolean" && field.kind !== "choice" && field.kind !== "ordered_choices",
  );
  // choices and values in catalog order, so a choice sits where its model declares it
  const ungroupedFields = fields.filter(
    (field) =>
      field.kind !== "boolean" && field.kind !== "amount" && field.group === null && field.hidden_when === null,
  );
  // amounts in the gateway's currency: with the typed-in fields, after the currency one
  const amountFields = fields.filter((field) => field.kind === "amount");
  // a currency changed in this form isn't saved yet: its rules are only known to the server
  const currencyEdited = values.currency !== undefined && values.currency !== stored("currency");
  const amountLowest = (field: GatewayFieldSpec) =>
    currencyEdited ? null : Number(gateway.defaults[field.key] ?? 0);
  const isAmountShownValid = (field: GatewayFieldSpec) => {
    const value = current(field.key);
    return value === "" || isAmountValid(value, amountLowest(field));
  };
  // conditional fields go under their own divider, named after the field they depend on
  const dependentFields = valueFields.filter(
    (field) => field.group === null && field.hidden_when !== null && isShown(field),
  );
  const dependsOn = dependentFields[0]?.hidden_when?.field;
  // the address the shop calls sits above the one the provider calls back
  const addressFields = ungroupedFields.filter((field) => field.kind === "url");
  const otherUngroupedFields = ungroupedFields.filter((field) => field.kind !== "url");
  // the minimum goes right under the last typed-in field, before the pickers
  const lastTextFieldIndex = otherUngroupedFields.findLastIndex(
    (field) => field.kind !== "choice" && field.kind !== "ordered_choices",
  );
  const isGroupOn = (key: string) => current(key) === "true";
  // a group: its switch, then the fields it shows while on
  const groups = fields
    .filter((field) => field.kind === "boolean" && field.group === field.key)
    // kept while on, so a channel switched off doesn't hide a switch still in use
    .filter(
      (toggle) =>
        !toggle.requires_all_channels ||
        (draftGateway.telegram_enabled && draftGateway.cabinet_enabled) ||
        isGroupOn(toggle.key),
    )
    .map((toggle) => ({
      toggle,
      fields: valueFields.filter((field) => field.group === toggle.key),
    }));
  const docsUrl = GATEWAY_DOCS_URLS[gateway.type];
  const logoUrl = GATEWAY_LOGOS[gateway.type];
  // a blank secret or required field keeps what is stored; a blank optional one clears it
  const clearable = (key: string) => {
    const field = fieldByKey.get(key);
    return field !== undefined && field.kind !== "secret" && !field.required;
  };
  const changedValues = Object.fromEntries(
    Object.entries(values).filter(([key, value]) => value !== stored(key) && (value !== "" || clearable(key))),
  );
  const settingsDirty = Object.keys(changedValues).length > 0;
  const channelsDirty = Object.keys(channelsDraft).length > 0;
  const recommended: RecommendedDraft = recommendedDraft ?? {
    on: gateway.is_recommended,
    method: gateway.recommended_method,
  };
  const recommendedDirty = recommendedDraft !== null;
  const savedMarkup = (key: MarkupKey) =>
    markups?.find((markup) => markup.gateway_type === gateway.type && (markup.method ?? "ALL") === key)?.percent;
  const markupValue = (key: MarkupKey) => {
    const saved = savedMarkup(key);
    return markupDraft[key] ?? (saved === undefined ? "" : String(Number(saved)));
  };
  // YooKassa's rows as the form has them now; any other gateway is one row
  const markupRowsShown = current("payment_methods")
    .split(",")
    .filter((value): value is MarkupKey => value === "ALL" || PAYMENT_METHOD_KINDS.includes(value as PaymentMethodKind));
  const markupRows: MarkupKey[] =
    gateway.type === "YOOKASSA" && markupRowsShown.length > 0 ? markupRowsShown : ["ALL"];
  // a row taken off the list since it was typed into is not saved
  const markupEntries = (Object.entries(markupDraft) as [MarkupKey, string][]).filter(([key]) =>
    markupRows.includes(key),
  );
  const gatewayMarkups = markups?.filter((markup) => markup.gateway_type === gateway.type) ?? [];
  const markupSavedOn = gatewayMarkups.length > 0;
  const markupOn = markupOnDraft ?? markupSavedOn;
  // switched off: every saved row of the gateway is taken off, shown or not
  const changedMarkups: [MarkupKey, string][] = markupOn
    ? markupEntries.filter(([key, value]) => {
        const percent = parseMarkup(value);
        return percent !== null && percent !== Number(savedMarkup(key) ?? 0);
      })
    : gatewayMarkups.map((markup) => [markup.method ?? "ALL", "0"]);
  const markupInvalid = markupOn && markupEntries.some(([, value]) => parseMarkup(value) === null);
  const amountInvalid = amountFields.some((field) => !isAmountShownValid(field));
  const dirty =
    (settingsDirty || channelsDirty || recommendedDirty || changedMarkups.length > 0) &&
    !markupInvalid &&
    !amountInvalid;
  const permissions = usePermissions();
  const canSetMarkups = permissions.includes("GATEWAYS_MARKUPS_SET");
  const canRecommend =
    permissions.includes("GATEWAYS_RECOMMENDED_SET") && permissions.includes("GATEWAYS_RECOMMENDED_CLEAR");
  const canUpdate = permissions.includes("GATEWAYS_UPDATE");
  const canSetChannels = permissions.includes("GATEWAYS_CHANNELS_UPDATE");
  const canTest = gateway.is_configured && permissions.includes("GATEWAYS_TEST");
  const bothChannels = gateway.telegram_enabled && gateway.cabinet_enabled;
  // both channels in one shop although the gateway could split them (a saved group would)
  const sharedShop =
    draftGateway.telegram_enabled &&
    draftGateway.cabinet_enabled &&
    gateway.is_configured &&
    groups.some((group) => group.toggle.requires_all_channels) &&
    !groups.some((group) => gateway.flags[group.toggle.key]);
  const testsPerChannel = bothChannels && gateway.splits_channels;
  // with one channel on, its shop
  const testChannel: TestPaymentChannel = gateway.telegram_enabled ? "BOT" : "CABINET";

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!dirty) return;

    setIsSubmitting(true);
    try {
      // two routes with their own permissions: channels go first, kept saved if the rest fails
      if (channelsDirty) {
        onChanged(await updateGatewayChannels(gateway.type, channelsDraft));
        setChannelsDraft({});
      }
      if (recommendedDirty) {
        onListChanged(
          await (recommended.on
            ? setRecommendedGateway(gateway.type, recommended.method)
            : clearRecommendedGateway()),
        );
        setRecommendedDraft(null);
      }
      if (changedMarkups.length > 0) {
        // the saved rows with the changes on top; 0 takes a row off
        const percents = new Map<MarkupKey, number>(
          gatewayMarkups.map((markup) => [markup.method ?? "ALL", Number(markup.percent)]),
        );
        for (const [key, value] of changedMarkups) percents.set(key, parseMarkup(value) ?? 0);
        const items = [...percents]
          .filter(([, percent]) => percent > 0)
          .map(([key, percent]) => ({ method: key === "ALL" ? null : key, percent: String(percent) }));
        onMarkupsChanged(await setGatewayMarkups(gateway.type, { items }));
        setMarkupDraft({});
        setMarkupOnDraft(null);
      }
      if (settingsDirty) {
        onChanged(await updateGatewaySettings(gateway.type, changedValues));
        setValues({});
        setListsShown({});
      }
      toast.success(t("common.saved"));
    } catch (err) {
      toast.error(getErrorMessage(err, t("common.errors.generic")));
    } finally {
      setIsSubmitting(false);
    }
  };

  // switches and choices wait for Save like every other field
  const setDraft = (key: string, value: string) =>
    setValues((prev) => {
      const { [key]: _, ...rest } = prev;
      return value === stored(key) ? rest : { ...prev, [key]: value };
    });

  const handleChannels = (channels: GatewayChannels) =>
    setChannelsDraft((prev) => {
      const next = { ...prev, ...channels };
      for (const key of ["telegram_enabled", "cabinet_enabled"] as const) {
        if (next[key] === gateway[key]) delete next[key];
      }
      return next;
    });

  const handleToggle = async () => {
    setIsToggling(true);
    try {
      onChanged(await setGatewayActive(gateway.type, !gateway.is_active));
    } catch (err) {
      toast.error(getErrorMessage(err, t("settings.gateways.toggleError")));
    } finally {
      setIsToggling(false);
    }
  };

  useEffect(() => {
    if (testOrderId === null || testStatus !== "PENDING") return;
    const timer = setInterval(() => {
      if (document.hidden) return;
      getTestPaymentStatus(testOrderId)
        .then(({ status }) => {
          if (status === "PENDING") return;
          setTestStatus(status);
          if (status === "PAID") toast.success(t("settings.gateways.testPaymentPaid"));
        })
        .catch(() => {});
    }, TEST_PAYMENT_POLL_MS);
    return () => clearInterval(timer);
  }, [testOrderId, testStatus, t]);

  const handleTestPayment = async (channel: TestPaymentChannel) => {
    // opened synchronously so the popup blocker treats it as user-initiated
    const tab = window.open("", "_blank");
    setIsTesting(true);
    try {
      const { order_id, confirmation_url } = await createTestPayment(
        gateway.type,
        channel,
        testMethod !== null && testMethods.includes(testMethod) ? testMethod : null,
      );
      setTestOrderId(order_id);
      setTestStatus("PENDING");
      if (tab && confirmation_url && isHttpsUrl(confirmation_url)) {
        tab.opener = null;
        tab.location.href = confirmation_url;
      } else {
        tab?.close();
        if (confirmation_url) toast.error(t("settings.gateways.testPaymentBadUrl"));
      }
    } catch (err) {
      tab?.close();
      toast.error(getErrorMessage(err, t("settings.gateways.testPaymentError")));
    } finally {
      setIsTesting(false);
    }
  };

  // the saved methods a shop offers one by one, each checked against the shop's contract
  const testMethods = (gateway.values.payment_methods ?? "")
    .split(",")
    .filter((value): value is PaymentMethodKind => PAYMENT_METHOD_KINDS.includes(value as PaymentMethodKind));
  // YooKassa's saved rows, the full page as null; any other gateway is one row
  const recommendableMethods: (PaymentMethodKind | null)[] = (gateway.values.payment_methods ?? "")
    .split(",")
    .filter((value) => value === "ALL" || PAYMENT_METHOD_KINDS.includes(value as PaymentMethodKind))
    .map((value) => (value === "ALL" ? null : (value as PaymentMethodKind)));
  const setRecommended = (next: RecommendedDraft) =>
    setRecommendedDraft(
      next.on === gateway.is_recommended && (!next.on || next.method === gateway.recommended_method) ? null : next,
    );
  const recommendedMethodGone =
    recommended.on && recommendableMethods.length > 0 && !recommendableMethods.includes(recommended.method);
  // a method taken off the list since it was picked: back to the full page
  const testMethodShown = testMethod !== null && testMethods.includes(testMethod) ? testMethod : "";
  const testButton = canTest && (
    <>
      {testMethods.length > 0 && (
        <SelectDropdown
          id={`gateway-${gateway.type}-test-method`}
          value={testMethodShown}
          options={["", ...testMethods].map((value) => ({
            value,
            label: t(`settings.gateways.choices.payment_methods.${value === "" ? "ALL" : value}` as ParseKeys),
          }))}
          placeholder={t("settings.gateways.testPaymentMethod")}
          icon={SlidersHorizontal}
          size="compact"
          onChange={(value) => setTestMethod(testMethods.find((method) => method === value) ?? null)}
          disabled={isTesting}
        />
      )}
      {testsPerChannel ? (
        <>
          <Button variant="glass" disabled={isTesting} onClick={() => void handleTestPayment("BOT")}>
            {t("settings.gateways.testPaymentTelegram")}
          </Button>
          <Button
            variant="glass"
            disabled={isTesting}
            onClick={() => void handleTestPayment("CABINET")}
          >
            {t("settings.gateways.testPaymentCabinet")}
          </Button>
        </>
      ) : (
        <Button variant="glass" isLoading={isTesting} onClick={() => void handleTestPayment(testChannel)}>
          {isTesting ? t("settings.gateways.testPaymentCreating") : t("settings.gateways.testPayment")}
        </Button>
      )}
      {testStatus !== null && (
        <span
          className={`text-xs ${
            testStatus === "PAID"
              ? "text-success"
              : testStatus === "PENDING"
                ? "text-muted-foreground"
                : "text-warning"
          }`}
        >
          {t(`settings.gateways.testPaymentStatus.${testStatus}`)}
        </span>
      )}
    </>
  );

  const renderFlag = (field: GatewayFieldSpec) => (
    // 2px past the panel's 14px: the switch under the row's own (16px in)
    <div key={field.key} className="flex items-center gap-3 pr-0.5">
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-foreground">
          {t(`settings.gateways.fields.${field.key}` as ParseKeys)}
        </p>
        <p className="text-xs text-muted-foreground">
          {t(`settings.gateways.flagHints.${field.key}` as ParseKeys)}
        </p>
      </div>
      {field.key === "relay_enabled" && <PaygateGuideDialog webhookUrl={webhookUrl} />}
      <Switch
        checked={current(field.key) === "true"}
        onChange={(enabled) => setDraft(field.key, String(enabled))}
        disabled={!canUpdate}
      />
    </div>
  );

  const renderChoiceField = (field: GatewayFieldSpec) => (
    <Field
      key={field.key}
      htmlFor={`gateway-${gateway.type}-${field.key}`}
      label={t(`settings.gateways.fields.${field.key}` as ParseKeys)}
      info={t(`settings.gateways.flagHints.${field.key}` as ParseKeys)}
    >
      <SelectDropdown
        id={`gateway-${gateway.type}-${field.key}`}
        value={current(field.key)}
        options={field.options.map((value) => ({
          value,
          label: t(`settings.gateways.choices.${field.key}.${value}` as ParseKeys),
        }))}
        placeholder={t(`settings.gateways.fields.${field.key}` as ParseKeys)}
        icon={SlidersHorizontal}
        variant="well"
        onChange={(value) => setDraft(field.key, value)}
        disabled={!canUpdate}
      />
    </Field>
  );

  const renderOrderedField = (field: GatewayFieldSpec) => {
    const shown = listsShown[field.key] ?? current(field.key) !== "";
    const toggle = (on: boolean) => {
      setListsShown((prev) => ({ ...prev, [field.key]: on }));
      // off: the gateway's one row; on again: what was saved
      setDraft(field.key, on ? (gateway.values[field.key] ?? "") : "");
    };
    return (
      <div key={field.key} className="flex flex-col gap-3">
        <div className="flex items-center gap-3 pr-0.5">
          <p className="flex min-w-0 flex-1 items-center gap-1.5 text-sm font-medium text-foreground">
            {t(`settings.gateways.fields.${field.key}` as ParseKeys)}
            <FieldHint text={t(`settings.gateways.flagHints.${field.key}` as ParseKeys)} />
          </p>
          <Switch checked={shown} onChange={toggle} disabled={!canUpdate} />
        </div>
        {/* wider than the fields: the rows reach out to a Row's insets, and a collapse clips */}
        <div className="-mx-3.5">
          <Collapse open={shown} className="px-3.5">
            <OrderedChoicesField
              options={field.options}
              value={current(field.key)}
              labelOf={(value) => t(`settings.gateways.choices.${field.key}.${value}` as ParseKeys)}
              iconOf={(value) => METHOD_LOGOS[value] ?? logoUrl}
              onChange={(value) => setDraft(field.key, value)}
              disabled={!canUpdate}
            />
          </Collapse>
        </div>
      </div>
    );
  };

  const fieldHint = (field: GatewayFieldSpec) => {
    if (field.key === "currency" && CURRENCY_HINT_GATEWAYS.has(gateway.type)) {
      return t(`settings.gateways.currencyHints.${gateway.type}` as ParseKeys);
    }
    if (field.key === "api_url" && API_URL_HINT_GATEWAYS.has(gateway.type)) {
      return t(`settings.gateways.apiUrlHints.${gateway.type}` as ParseKeys);
    }
    const hintKey = `settings.gateways.fieldHints.${field.key}`;
    return i18n.exists(hintKey) ? t(hintKey as ParseKeys) : undefined;
  };

  const renderValueField = (field: GatewayFieldSpec) => {
    // once configured, a blank field keeps the stored value
    const waived = field.required_unless !== null && isGroupOn(field.required_unless);
    // a group being switched on is saved with its fields, even on a working gateway
    const mustFill =
      !waived &&
      (field.group !== null
        ? isGroupOn(field.group) && (!gateway.flags[field.group] || !gateway.is_configured)
        : (field.required || field.required_unless !== null) && !gateway.is_configured);
    const suffixKey = `settings.gateways.suffixes.${field.key}`;
    const suffix =
      field.kind === "amount"
        ? currencySymbol(gateway.currency)
        : i18n.exists(suffixKey)
          ? t(suffixKey as ParseKeys)
          : undefined;
    const rawDefault = gateway.defaults[field.key];
    // an amount reads with the locale's decimal separator: "0,1 $" in Russian
    const fallback =
      field.kind === "amount" && rawDefault !== undefined
        ? Number(rawDefault).toLocaleString(i18n.language)
        : rawDefault;
    const inputProps = {
      id: `gateway-${gateway.type}-${field.key}`,
      inputMode: inputModeFor(field),
      // a secret is never sent back, so its field starts empty; the rest show what is stored
      value: values[field.key] ?? (field.kind === "secret" ? "" : stored(field.key)),
      onChange: (event: ChangeEvent<HTMLInputElement>) =>
        setValues((prev) => ({
          ...prev,
          [field.key]: sanitizeFieldValue(field, event.target.value),
        })),
      // only a secret keeps what is stored when left blank; it is never shown
      placeholder:
        field.kind === "secret"
          ? t("settings.gateways.placeholder")
          : fallback !== undefined
            ? t("settings.gateways.defaultValue", { value: suffix ? `${fallback} ${suffix}` : fallback })
            : undefined,
      disabled: !canUpdate,
    };
    return (
      <Field
        key={field.key}
        label={t(`settings.gateways.fields.${field.key}` as ParseKeys)}
        htmlFor={inputProps.id}
        required={mustFill}
        info={fieldHint(field)}
        error={
          field.kind === "amount" && !isAmountShownValid(field)
            ? t(
                Number.isInteger(Number(rawDefault)) && !currencyEdited
                  ? "settings.gateways.amountInvalidWhole"
                  : "settings.gateways.amountInvalid",
                { min: (currencyEdited ? 0.1 : Number(rawDefault)).toLocaleString(i18n.language) },
              )
            : undefined
        }
      >
        {field.kind === "secret" ? (
          // "off" is ignored on password fields: the browser would offer the admin's saved password
          <PasswordInput {...inputProps} autoComplete="new-password" />
        ) : (
          <Input
            {...inputProps}
            autoComplete="off"
            suffix={suffix}
          />
        )}
      </Field>
    );
  };

  return (
    <Row
      // a new Collapse on folding: it closes without animating, so the rows are at their folded places at once
      key={folded ? "folded" : "unfolded"}
      glyph={
        logoUrl ? (
          <img src={logoUrl} alt="" className="size-[22px] object-contain" />
        ) : (
          <span className="text-sm font-semibold">{label.charAt(0)}</span>
        )
      }
      label={label}
      description={
        <span className={`flex items-center gap-1.5 ${gateway.is_configured ? "text-success" : "text-warning"}`}>
          <span className="size-1.5 rounded-full bg-current" />
          {t(gateway.is_configured ? "settings.gateways.configured" : "settings.gateways.notConfigured")}
        </span>
      }
      expanded={isOpen}
      onClick={() => setIsOpen((open) => !open)}
      onSubmit={(event) => void handleSubmit(event)}
      panel={
        <>
          <ChannelTiles
            gateway={draftGateway}
            onChange={handleChannels}
            disabled={!canSetChannels}
            sharedShop={sharedShop}
          />
          {flagFields.map((field) => renderFlag(field))}
          <div className="flex flex-col gap-3">
            <div className="flex items-center gap-3 pr-0.5">
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium text-foreground">{t("settings.gateways.recommended")}</p>
                <p className="text-xs text-muted-foreground">
                  {recommended.on && !gateway.is_recommended && recommendedElsewhere !== null
                    ? t("settings.gateways.recommendedReplaces", {
                        name: t(`settings.gateways.types.${recommendedElsewhere}` as ParseKeys),
                      })
                    : recommendedMethodGone
                      ? t("settings.gateways.recommendedMethodGone")
                      : t("settings.gateways.recommendedHint")}
                </p>
              </div>
              <Switch
                checked={recommended.on}
                onChange={(on) =>
                  setRecommended({
                    on,
                    // switched on afresh: the shop's first row, not the full page
                    method:
                      gateway.is_recommended && recommendableMethods.includes(gateway.recommended_method)
                        ? gateway.recommended_method
                        : (recommendableMethods[0] ?? null),
                  })
                }
                disabled={!canRecommend}
              />
            </div>
            {recommended.on && recommendableMethods.length > 1 && (
              <Field label={t("settings.gateways.recommendedMethod")} htmlFor={`gateway-${gateway.type}-recommended`}>
                <SelectDropdown
                  id={`gateway-${gateway.type}-recommended`}
                  value={recommended.method ?? "ALL"}
                  options={recommendableMethods.map((method) => ({
                    value: method ?? "ALL",
                    label: t(`settings.gateways.choices.payment_methods.${method ?? "ALL"}` as ParseKeys),
                  }))}
                  placeholder={t("settings.gateways.recommendedMethod")}
                  icon={SlidersHorizontal}
                  variant="well"
                  onChange={(value) =>
                    setRecommended({
                      on: true,
                      method: recommendableMethods.find((method) => (method ?? "ALL") === value) ?? null,
                    })
                  }
                  disabled={!canRecommend}
                />
              </Field>
            )}
          </div>
          {addressFields.map(renderValueField)}
          {webhookUrl !== null && (
            <Field label={t("settings.gateways.webhookLabel")} htmlFor={`gateway-${gateway.type}-webhook`}>
              <CopyInput id={`gateway-${gateway.type}-webhook`} value={webhookUrl} />
            </Field>
          )}
          {otherUngroupedFields.map((field, index) => (
            <Fragment key={field.key}>
              {field.kind === "choice"
                ? renderChoiceField(field)
                : field.kind === "ordered_choices"
                  ? renderOrderedField(field)
                  : renderValueField(field)}
              {index === lastTextFieldIndex && amountFields.map(renderValueField)}
            </Fragment>
          ))}
          {lastTextFieldIndex === -1 && amountFields.map(renderValueField)}
          {dependsOn !== undefined && (
            <LabeledDivider>{t(`settings.gateways.dependentGroups.${dependsOn}` as ParseKeys)}</LabeledDivider>
          )}
          {dependentFields.map(renderValueField)}
          {groups.map(({ toggle, fields: groupFields }) => (
            <div key={toggle.key} className="flex flex-col gap-3 border-t border-white/[0.08] pt-3">
              {renderFlag(toggle)}
              <Collapse open={isGroupOn(toggle.key)} className="flex flex-col gap-3">
                {groupFields.map(renderValueField)}
              </Collapse>
            </div>
          ))}
          {markups !== null && (
            <MarkupFields
              gatewayType={gateway.type}
              rows={markupRows}
              value={markupValue}
              onChange={(key, value) => setMarkupDraft((prev) => ({ ...prev, [key]: value }))}
              on={markupOn}
              onToggle={(on) => setMarkupOnDraft(on === markupSavedOn ? null : on)}
              disabled={!canSetMarkups}
            />
          )}
          {(fields.length > 0 && canUpdate) || canSetChannels || canRecommend || canSetMarkups ? (
            // 4px on the fold-out's 12px gap: 16px above Save, as in a Section's footer
            <div className="mt-1">
              <SaveFooter flush dirty={dirty} saving={isSubmitting} beside={testButton} />
            </div>
          ) : (
            testButton && <div className="flex flex-wrap items-center gap-3">{testButton}</div>
          )}
        </>
      }
    >
      {dragHandle}
      {docsUrl && (
        <Pressable
          as="a"
          href={docsUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="flex size-8 shrink-0 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-white/[0.06] hover:text-foreground"
        >
          <BookOpen className="size-3.5" />
        </Pressable>
      )}
      <Switch
        checked={gateway.is_active}
        onChange={() => void handleToggle()}
        disabled={!permissions.includes("GATEWAYS_ACTIVE_SET") || isToggling || !gateway.is_configured}
      />
    </Row>
  );
}
