import { useState } from 'react';
import Icon from './WorkspaceIcon';

type Props = { branded: boolean; price: string; includeCompanyDetails: boolean };

export default function QuoteSample({ branded, price, includeCompanyDetails }: Props) {
  const [expanded, setExpanded] = useState(false);
  const samplePrice = price && price.length <= 16 ? price : '4 200 000';
  return (
    <aside className="quote-sample" aria-label="Пример оформления КП">
      <button type="button" className="sample-toggle" aria-controls="sample-page"
        aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <Icon name="document"/>Пример оформления<Icon name="down"/>
      </button>
      <figure id="sample-page">
        <div className="sample-stack" aria-hidden="true">
          <svg viewBox="0 0 300 424" fill="#192331" fontFamily="Arial, sans-serif">
            <rect width="300" height="424" fill="white"/>
            {branded && <g fontWeight="bold">
              <rect x="16" y="10" width="21" height="21" rx="4" fill="#14171b"/>
              <text x="19" y="23" fill="white" fontSize="8">AST</text>
              <text x="43" y="24" fontSize="10">АСТ</text>
            </g>}
            <text x="280" y="23" textAnchor="end" fontSize="8">Коммерческое предложение</text>
            <path d="M286 13v13" stroke="#ef393c" strokeWidth="2"/>
            <rect y="40" width="300" height="153" fill="#161a1f"/>
            <image href="/auto-business-hero.png" x="96" y="40" width="204" height="153" preserveAspectRatio="xMaxYMid slice"/>
            <g fill="white">
              <text x="15" y="74" fontSize="8" letterSpacing="2">AUDI</text>
              <text x="14" y="102" fontSize="25">A6</text>
              <text x="15" y="121" fontSize="9">45 TFSI</text>
              <path d="M15 136h24" stroke="#ff3d42" strokeWidth="2"/>
              <text x="15" y="156" fontSize="7" letterSpacing="1">QUATTRO</text>
              <text x="287" y="64" fontSize="16" textAnchor="end">2025</text>
            </g>
            <rect x="16" y="180" width="270" height="53" rx="3" fill="white"/>
            <path d="M16 183v44" stroke="#ef393c" strokeWidth="2.5"/>
            <text x="25" y="196" fontSize="6" fill="#bc282f" letterSpacing="1">ЦЕНА С НДС</text>
            <text x="24" y="216" fontWeight="bold" fontSize={samplePrice.length > 11 ? 12 : 16}>{samplePrice} ₽</text>
            <g fontSize="11"><text x="165" y="207">245 л.с.</text><text x="214" y="207">2,0 л</text><text x="253" y="207">4WD</text></g>
            <path d="M16 241H284" stroke="#e1e4e6"/>
            <g fontSize="7" letterSpacing=".8" fontWeight="bold">
              <text x="23" y="263">АВТОМОБИЛЬ</text><text x="163" y="263">ОСНАЩЕНИЕ</text>
            </g>
            <path d="M16 257v6m140-6v6" stroke="#ef393c" strokeWidth="2.5"/>
            <g fontSize="8">
              {['Седан', 'Бензин', 'Автомат', 'Полный', 'Серебристый'].map((value, i) => (
                <g key={value} transform={`translate(0 ${284 + 17 * i})`}>
                  <text x="16" fill="#697786">{['Кузов', 'Двигатель', 'Коробка', 'Привод', 'Цвет'][i]}</text>
                  <text x="135" textAnchor="end">{value}</text>
                </g>
              ))}
              {['Климат-контроль', 'Камера заднего вида', 'Подогрев сидений', 'Светодиодные фары', 'Круиз-контроль'].map((value, i) => (
                <g key={value} transform={`translate(0 ${284 + 17 * i})`}>
                  <circle cx="157" cy="-3" r="1.7" fill="#ef393c"/><text x="164">{value}</text>
                </g>
              ))}
            </g>
            <rect y="395" width="300" height="29" fill="#1d232c"/>
            <path d="M0 395h80" stroke="#ef393c" strokeWidth="2"/>
            {branded && <g fill="white" fontSize="8" fontWeight="bold">
              <text x="16" y="412">АСТ</text>
              <text x="284" y="408" textAnchor="end">avtonds.ru</text>
              <text x="284" y="417" textAnchor="end" fontSize="6">zakaz@avtonds.ru</text>
            </g>}
          </svg>
        </div>
        <figcaption>
          <strong>Пример оформления</strong>
          <span>{branded ? 'С логотипом и контактами АСТ' : 'Без логотипа и контактов АСТ'}</span>
          {includeCompanyDetails && <span>На второй странице — реквизиты ООО «АСТ»</span>}
        </figcaption>
      </figure>
    </aside>
  );
}
