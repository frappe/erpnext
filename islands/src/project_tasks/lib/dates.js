const moment = () => window.moment;

const day = (value) => moment()(value).startOf("day");

export const days_until = (value) => day(value).diff(moment()().startOf("day"), "days");

export { short_date } from "../../project_overview/format.js";

export const long_date = (value) => moment()(value).format("D MMMM YYYY");
