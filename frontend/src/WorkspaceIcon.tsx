const paths = {
  document: <><path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1Z"/><path d="M14 3.5v4h4M8.5 12h6.5M8.5 15.5h6.5"/></>,
  link: <><path d="M10 13.5a4 4 0 0 0 5.7 0l2.8-2.8a4 4 0 0 0-5.7-5.7l-1.6 1.6"/><path d="M14 10.5a4 4 0 0 0-5.7 0l-2.8 2.8a4 4 0 0 0 5.7 5.7l1.6-1.6"/></>,
  clock: <><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v5l3 2"/></>,
  external: <><path d="M13 5h6v6M19 5l-8 8"/><path d="M18 13v5H6V6h5"/></>,
  refresh: <><path d="M19 8a7.5 7.5 0 0 0-12.5-2L4.5 8M5 4v4h4"/><path d="M5 16a7.5 7.5 0 0 0 12.5 2l2-2M19 20v-4h-4"/></>,
  plus: <path d="M12 5v14M5 12h14"/>,
  check: <path d="m5 12 4.5 4.5L19 7"/>,
  close: <path d="m6 6 12 12M18 6 6 18"/>,
  chat: <><path d="M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-8l-6 3v-3a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z"/><path d="M7.5 9h9m-9 4h6"/></>,
  mail: <><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m4 7 8 6 8-6"/></>,
  user: <><circle cx="12" cy="8" r="4"/><path d="M4.5 21a7.5 7.5 0 0 1 15 0"/></>,
  logout: <path d="M10 4H5v16h5m5-13 5 5-5 5m5-5H9"/>,
  exclude: <><circle cx="12" cy="12" r="9"/><path d="m6 6 12 12"/></>,
  down: <path d="m6 9 6 6 6-6"/>,
  price: <path d="M8 21V4h6a4.5 4.5 0 0 1 0 9H5m0 4h10"/>,
  list: <path d="M9 6h11M9 12h11M9 18h11M4 6h.5M4 12h.5M4 18h.5"/>,
  search: <><circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/></>,
  edit: <path d="m4 16 12-12a2.8 2.8 0 0 1 4 4L8 20l-5 1zM14 6l4 4"/>,
  trash: <path d="M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15m-9 4v7m4-7v7"/>,
  info: <><circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.2"/></>,
  alert: <><circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 3v.2"/></>,
  more: <path d="M5 12h.2m6.7 0h.2m6.7 0h.2" strokeWidth="3"/>,
  send: <path d="m3 10 18-7-7 18-3-8-8-3Zm8 3L21 3"/>,
  store: <path d="M4 11v9h16v-9M5 4h14l2 5a3 3 0 0 1-6 0 3 3 0 0 1-6 0 3 3 0 0 1-6 0l2-5ZM9 20v-6h6v6"/>,
};

export default function Icon({ name }: { name: keyof typeof paths }) {
  return (
    <svg className="work-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {paths[name]}
    </svg>
  );
}
