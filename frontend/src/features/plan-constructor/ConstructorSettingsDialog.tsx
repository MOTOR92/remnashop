import { Package, Plus, SlidersHorizontal, Trash2 } from "lucide-react";
import { useState } from "react";
import type { FormEvent } from "react";
import { useTranslation } from "react-i18next";

import { getConstructorSettings, setConstructorSettings } from "@entities/plans/api";
import type { ConstructorSettings, Plan } from "@entities/plans/api";
import { getErrorMessage } from "@shared/api/http";
import { toast } from "@shared/lib/toast";
import { useAsyncResource } from "@shared/lib/use-async-resource";
import { Button } from "@shared/ui/Button";
import { ChoiceChip } from "@shared/ui/ChoiceChip";
import { GLASS_DIALOG_BODY_CLASS, GLASS_DIALOG_FOOTER_CLASS } from "@shared/ui/classes";
import { DialogCard } from "@shared/ui/glass/DialogCard";
import { DialogHeader } from "@shared/ui/glass/DialogHeader";
import { ErrorState } from "@shared/ui/glass/EmptyState";
import { Field } from "@shared/ui/glass/Field";
import { Input } from "@shared/ui/glass/Input";
import { Row } from "@shared/ui/glass/Row";
import { Switch } from "@shared/ui/glass/Switch";
import { IconButton } from "@shared/ui/IconButton";
import { LoadMoreButton } from "@shared/ui/LoadMoreButton";
import { Modal } from "@shared/ui/Modal";
import { useModalClose } from "@shared/ui/modal-hooks";
import { SearchField } from "@shared/ui/SearchField";
import { Spinner } from "@shared/ui/Spinner";
import { Tag } from "@shared/ui/Tag";

const PAGE_SIZE = 30;
const OPTION_ID = /^[a-z0-9][a-z0-9_.-]{0,63}$/;

export function ConstructorSettingsDialog({ plans, onClose }: { plans: Plan[]; onClose: () => void }) {
  const { t } = useTranslation();
  const [state, reload] = useAsyncResource(getConstructorSettings);
  return (
    <Modal onClose={onClose} size="xl" scrollable>
      <DialogHeader icon={SlidersHorizontal} title={t("plans.constructor.title")} subtitle={t("plans.constructor.subtitle")} />
      {state.kind === "loading" && <Spinner size="page" />}
      {state.kind === "error" && (
        <div className={GLASS_DIALOG_BODY_CLASS}>
          <ErrorState text={t("common.loadError")} />
          <Button variant="glass" onClick={reload}>{t("errors.retry")}</Button>
        </div>
      )}
      {state.kind === "ready" && <Editor plans={plans} initial={state.data} />}
    </Modal>
  );
}

function Editor({ plans, initial }: { plans: Plan[]; initial: ConstructorSettings }) {
  const { t } = useTranslation();
  const close = useModalClose();
  const [enabled, setEnabled] = useState(initial.enabled);
  const [options, setOptions] = useState(initial.catalog?.options ?? []);
  const [assignments, setAssignments] = useState(() => new Map(
    (initial.catalog?.variants ?? []).map(v => [v.plan_id, v.option_ids]),
  ));
  const [id, setId] = useState("");
  const [label, setLabel] = useState("");
  const [query, setQuery] = useState("");
  const [selectedOnly, setSelectedOnly] = useState(false);
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [busy, setBusy] = useState(false);
  const eligible = plans.filter(p => !p.is_trial && p.traffic_limit > 0 && p.device_limit > 0);
  const known = new Set(eligible.map(p => p.id));
  const missing = [...assignments.keys()].filter(planId => !known.has(planId));
  const needle = query.trim().toLowerCase();
  const visible = eligible.filter(p => (!selectedOnly || assignments.has(p.id)) &&
    (!needle || p.name.toLowerCase().includes(needle) || String(p.id) === needle ||
      String(p.traffic_limit) === needle || String(p.device_limit) === needle));
  const canAdd = options.length < 64 && OPTION_ID.test(id) && Boolean(label.trim()) && !options.some(o => o.id === id);
  const removeOption = (optionId: string) => {
    setOptions(prev => prev.filter(o => o.id !== optionId));
    setAssignments(prev => new Map([...prev].map(([planId, ids]) => [planId, ids.filter(x => x !== optionId)])));
  };
  const toggleVariant = (planId: number) => setAssignments(prev => {
    const next = new Map(prev);
    if (next.has(planId)) next.delete(planId);
    else next.set(planId, []);
    return next;
  });
  const toggleOption = (planId: number, optionId: string) => setAssignments(prev => {
    const next = new Map(prev);
    const ids = next.get(planId);
    if (ids !== undefined) next.set(planId, ids.includes(optionId) ? ids.filter(x => x !== optionId) : [...ids, optionId]);
    return next;
  });
  const invalid = (enabled && (!assignments.size || missing.length > 0)) ||
    options.some(o => !o.label.trim()) || assignments.size > 10000;
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (invalid || busy) return;
    setBusy(true);
    try {
      await setConstructorSettings({
        enabled,
        catalog: assignments.size ? {
          version: 1,
          options: options.map(o => ({ ...o, label: o.label.trim() })),
          variants: [...assignments].map(([plan_id, option_ids]) => ({ plan_id, option_ids })),
        } : null,
      });
      toast.success(t("plans.constructor.saved"));
      close();
    } catch (error) {
      toast.error(getErrorMessage(error, t("plans.constructor.error")));
    } finally { setBusy(false); }
  };

  return (
    <form onSubmit={event => void save(event)} className="flex min-h-0 flex-1 flex-col">
      <div className={`${GLASS_DIALOG_BODY_CLASS} flex flex-col gap-3`}>
        <DialogCard>
          <Row icon={SlidersHorizontal} label={t("plans.constructor.enabled")} description={t("plans.constructor.enabledHint")}>
            <Switch checked={enabled} onChange={setEnabled} disabled={busy} />
          </Row>
        </DialogCard>
        <DialogCard variant="form" title={t("plans.constructor.options")}>
          {options.map(o => (
            <div className="flex items-center gap-2" key={o.id}>
              <Tag>{o.id}</Tag>
              <Input className="flex-1" aria-label={o.id} value={o.label} maxLength={120} disabled={busy}
                onChange={event => setOptions(prev => prev.map(x => x.id === o.id ? { ...x, label: event.target.value } : x))} />
              <IconButton size="8" tone="danger" aria-label={t("common.delete")} disabled={busy} onClick={() => removeOption(o.id)}>
                <Trash2 className="size-4" />
              </IconButton>
            </div>
          ))}
          <div className="grid gap-2 sm:grid-cols-2">
            <Field label={t("plans.constructor.optionId")} htmlFor="constructor-option-id">
              <Input id="constructor-option-id" value={id} maxLength={64} disabled={busy} onChange={event => setId(event.target.value)} />
            </Field>
            <Field label={t("plans.constructor.optionLabel")} htmlFor="constructor-option-label">
              <Input id="constructor-option-label" value={label} maxLength={120} disabled={busy} onChange={event => setLabel(event.target.value)} />
            </Field>
          </div>
          <Button variant="glass" type="button" disabled={!canAdd || busy} onClick={() => {
            if (!canAdd) return;
            setOptions(prev => [...prev, { id, label: label.trim() }]);
            setId(""); setLabel("");
          }}><Plus className="size-4" />{t("common.add")}</Button>
        </DialogCard>
        <DialogCard variant="form" title={t("plans.constructor.variants")}>
          <p className="text-sm text-muted-foreground">{t("plans.constructor.variantsHint")}</p>
          <div className="flex flex-wrap items-center gap-2">
            <SearchField id="constructor-plan-search" value={query} placeholder={t("plans.constructor.search")}
              onChange={value => { setQuery(value); setLimit(PAGE_SIZE); }} />
            <ChoiceChip active={selectedOnly} aria-pressed={selectedOnly} onClick={() => {
              setSelectedOnly(v => !v); setLimit(PAGE_SIZE);
            }}>{t("plans.constructor.selectedOnly")}</ChoiceChip>
            <Tag>{assignments.size}</Tag>
          </div>
          {missing.map(planId => (
            <Row key={planId} label={t("plans.constructor.missingPlan", { id: planId })}>
              <Button variant="glassDanger" size="sm" type="button" disabled={busy} onClick={() => toggleVariant(planId)}>{t("common.delete")}</Button>
            </Row>
          ))}
          {visible.slice(0, limit).map(plan => (
            <div key={plan.id} className="flex flex-col gap-1">
              <Row icon={Package} label={plan.name}
                description={t("plans.constructor.limits", { traffic: plan.traffic_limit, devices: plan.device_limit })}>
                <Tag>{t(plan.is_active ? "plans.filters.active" : "plans.filters.inactive")}</Tag>
                <ChoiceChip active={assignments.has(plan.id)} aria-pressed={assignments.has(plan.id)} disabled={busy}
                  onClick={() => toggleVariant(plan.id)}>{t("plans.constructor.include")}</ChoiceChip>
              </Row>
              {assignments.has(plan.id) && <div className="flex flex-wrap gap-1.5 px-3.5 pb-2">
                {options.map(o => <ChoiceChip key={o.id} size="sm" disabled={busy}
                  active={assignments.get(plan.id)?.includes(o.id) ?? false}
                  aria-pressed={assignments.get(plan.id)?.includes(o.id) ?? false}
                  onClick={() => toggleOption(plan.id, o.id)}>{o.label || o.id}</ChoiceChip>)}
              </div>}
            </div>
          ))}
          {limit < visible.length && <LoadMoreButton shown={limit} total={visible.length} onClick={() => setLimit(n => n + PAGE_SIZE)} />}
        </DialogCard>
      </div>
      <div className={`${GLASS_DIALOG_FOOTER_CLASS} shrink-0 items-center`}>
        <div className="flex-1" />
        <Button variant="glass" type="button" onClick={close} disabled={busy}>{t("common.cancel")}</Button>
        <Button variant="glassAccent" type="submit" disabled={invalid} isLoading={busy}>{t("common.save")}</Button>
      </div>
    </form>
  );
}
