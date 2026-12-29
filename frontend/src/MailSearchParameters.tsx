import { useId, useState } from 'react';
import Icon from './WorkspaceIcon';

type Parameter = { label: string; value: string };
type Vehicle = { vehicle: string; fields: Parameter[] };

export type SearchParameters = {
  extracted_parameters?: (Vehicle | null)[] | null;
  search_conditions?: Vehicle[];
};

function ParameterList({ fields }: { fields: Parameter[] }) {
  return <dl>
    {fields.map(({ label, value }, i) => <div key={i}>
      <dt>{label === 'По данным каталога для поиска' ? 'Из каталога' : label}</dt>
      <dd>{value}</dd>
    </div>)}
  </dl>;
}

function Expandable({ label, children }: { label: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return <div className="mail-parameter-details">
    <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(value => !value)}>
      {label}<Icon name="down"/>
    </button>
    <div id={id} hidden={!open}>{open && children}</div>
  </div>;
}

function VehicleList({ items }: { items: (Vehicle | null)[] }) {
  return <>{items.map((item, index) => {
    const fields = item?.fields.filter(field => field.label !== 'Повторный поиск') ?? [];
    const retries = item?.fields.filter(field => field.label === 'Повторный поиск') ?? [];
    return <div className="mail-parameter-vehicle" key={index}>
      <strong>{items.length > 1 && `${index + 1}. `}{item?.vehicle || 'Не удалось распознать автомобиль'}</strong>
      {fields.length > 0 && <ParameterList fields={fields}/>}
      {retries.length > 0 && <Expandable label={`Повторные поиски · ${retries.length}`}>
        <ol>{retries.map(({ value }, i) => <li key={i}>{value}</li>)}</ol>
      </Expandable>}
    </div>;
  })}</>;
}

export default function MailSearchParameters({ item }: { item: SearchParameters }) {
  const extracted = item.extracted_parameters;
  const applied = item.search_conditions ?? [];
  if (!extracted?.length && !applied.length) return null;
  return <section className="mail-parameters">
    <h3>Параметры поиска <small>{extracted?.length ? 'Из письма' : 'По данным поиска'}</small></h3>
    {extracted?.length ? <>
      <VehicleList items={extracted}/>
      {applied.length > 0 && <Expandable label="Фильтры на площадках">
        <VehicleList items={applied}/>
      </Expandable>}
    </> : <>
      <VehicleList items={applied}/>
      <p>Исходный разбор письма не сохранён. Показаны условия, с которыми запустили поиск.</p>
    </>}
  </section>;
}
