"""Поколения, обозначения кузовов и идентификаторы из публичных каталогов площадок."""

from dataclasses import dataclass

from app.domain.taxonomy import lexus_model_family, model_comparison_key


@dataclass(frozen=True, slots=True)
class Generation:
    """Хранит номер поколения, коды кузовов и идентификаторы выпусков Авто.ру.

    Включены модели с общей нумерацией поколений на обеих площадках.
    Идентификаторы идут от исходного выпуска к последовательным рестайлингам.

    :ivar number: Порядковый номер поколения.
    :ivar codes: Заводские обозначения кузовов.
    :ivar auto_ru_ids: Идентификаторы Авто.ру.
    """

    number: int
    codes: tuple[str, ...]
    auto_ru_ids: tuple[int, ...]

    @property
    def label(self) -> str:
        """Возвращает понятное обозначение для истории поиска.

        :returns: Подпись для отображения.
        """
        codes = f" ({'/'.join(self.codes)})" if self.codes else ""
        return f"{self.number}-е поколение{codes}"


_GENERATIONS: dict[tuple[str, str], tuple[Generation, ...]] = {
    ("Toyota", "RAV4"): (
        Generation(6, ("XA60",), (24084866,)),
        Generation(5, ("XA50",), (21503034,)),
    ),
    ("Toyota", "Land Cruiser Prado"): (Generation(5, ("J250", "250 SERIES"), (23669252,)),),
    ("BMW", "X5"): (
        Generation(5, ("G65",), (25069841,)),
        Generation(4, ("G05", "G18"), (21307931, 23510867)),
        Generation(3, ("F15",), (10382710,)),
        Generation(2, ("E70",), (2305679, 6275089)),
        Generation(1, ("E53",), (3473288, 4601198)),
    ),
    ("BMW", "X6"): (
        Generation(3, ("G06",), (21610786, 23512081)),
        Generation(2, ("F16",), (20158768,)),
        Generation(1, ("E71",), (2433253, 8494705)),
    ),
    ("BMW", "X7"): (Generation(1, ("G07",), (21406086, 23263237)),),
    ("BMW", "X3"): (
        Generation(4, ("G45", "G48"), (23987547,)),
        Generation(3, ("G01",), (21029610, 22906784)),
        Generation(2, ("F25",), (6509360, 20156797)),
    ),
    ("BMW", "X4"): (
        Generation(2, ("G02",), (21203948, 22907777)),
        Generation(1, ("F26",), (20102727,)),
    ),
    ("BMW", "X1"): (
        Generation(3, ("U11", "U12"), (23291025,)),
        Generation(2, ("F48", "F49"), (20583308, 21574693)),
        Generation(1, ("E84",), (5017453, 8246645)),
    ),
    ("BMW", "3-Series"): (
        Generation(8, ("G50", "G5X"), (25131329,)),
        Generation(7, ("G20", "G21", "G2X"), (21398591, 23275857, 23979176)),
        Generation(6, ("F30", "F31", "F3X"), (7744658, 20548423)),
    ),
    ("BMW", "5-Series"): (
        Generation(8, ("G60", "G61", "G68"), (23608883,)),
        Generation(7, ("G30", "G31", "G38"), (20856169, 22212692)),
        Generation(6, ("F10", "F11", "F07", "F18"), (6088519, 10436648)),
    ),
    ("BMW", "7-Series"): (
        Generation(7, ("G70",), (23259277, 25034089)),
        Generation(6, ("G11", "G12"), (20619259, 21473050)),
        Generation(5, ("F01", "F02", "F04"), (3619723, 8277751)),
    ),
    ("BMW", "M5"): (
        Generation(7, ("G90", "G99"), (23989035,)),
        Generation(6, ("F90",), (21073904, 22361368)),
        Generation(5, ("F10",), (7742573, 22613592)),
    ),
    ("Mercedes-Benz", "GLE"): (
        Generation(2, ("V167", "W167"), (21426162, 23542856, 25021776)),
        Generation(1, ("W166",), (20529976,)),
    ),
    ("Mercedes-Benz", "GLE Coupe"): (
        Generation(2, ("C167",), (21733140, 23544160, 25023238)),
        Generation(1, ("C292",), (20493393,)),
    ),
    ("Mercedes-Benz", "GLS"): (
        Generation(2, ("X167",), (21600734, 23655169, 25021753)),
        Generation(1, ("X166",), (20712531,)),
    ),
    ("Mercedes-Benz", "GLC"): (
        Generation(2, ("X254",), (23296353,)),
        Generation(1, ("X253",), (20628117, 21558856)),
    ),
    ("Mercedes-Benz", "GLC Coupe"): (
        Generation(2, ("C254",), (23556639,)),
        Generation(1, ("C253",), (20771543, 21564050)),
    ),
    ("Mercedes-Benz", "E-Class"): (
        Generation(6, ("W214", "S214", "V214"), (23584850,)),
        Generation(5, ("W213", "S213", "C238", "A238", "V213"), (20743500, 22284156)),
        Generation(4, ("W212", "S212", "C207"), (4593251, 9259583)),
    ),
    ("Mercedes-Benz", "S-Class"): (
        Generation(7, ("W223", "V223", "Z223"), (22491729, 24988866)),
        Generation(6, ("W222", "C217", "A217", "X222"), (10380501, 21016128)),
        Generation(5, ("W221",), (2307743, 4863733)),
    ),
    ("Mercedes-Benz", "G-Class"): (Generation(3, ("W465", "N465"), (21188720, 23919023)),),
    ("Mercedes-Benz", "C-Class"): (
        Generation(5, ("W206", "S206"), (22779665,)),
        Generation(4, ("W205", "S205", "C205", "A205"), (20089956, 21291732)),
        Generation(3, ("W204",), (2307688, 7308824)),
    ),
    ("Mercedes-Benz", "V-Class"): (Generation(3, ("W447",), (23983745, 20109722, 23963589)),),
    ("Audi", "Q7"): (
        Generation(3, ("G8",), (25061062,)),
        Generation(2, ("4M",), (20368749, 21646875, 23883368)),
        Generation(1, ("4L",), (2305494, 6468119)),
    ),
    ("Audi", "Q8"): (Generation(1, ("4M",), (21315288, 23760603)),),
    ("Audi", "Q5"): (
        Generation(3, ("GU",), (24005573,)),
        Generation(2, ("FY",), (20849216, 22408434)),
        Generation(1, ("8R",), (3784280, 8351293)),
    ),
    ("Audi", "Q3"): (
        Generation(3, ("FJ",), (24087788,)),
        Generation(2, ("F3",), (21356775,)),
        Generation(1, ("8U",), (7341708, 20293979)),
    ),
    ("Audi", "A4"): (
        Generation(5, ("B9",), (20637504, 21460328)),
        Generation(4, ("B8",), (2323576, 7754683)),
        Generation(3, ("B7",), (2305334,)),
    ),
    ("Audi", "A6"): (
        Generation(6, ("C9",), (24069969,)),
        Generation(5, ("C8",), (21210593, 23605833)),
        Generation(4, ("C7",), (6937659, 20246005)),
    ),
    ("Audi", "A8"): (
        Generation(4, ("D5",), (21040120, 23141438)),
        Generation(3, ("D4",), (6155077, 20071435)),
    ),
    ("Porsche", "Cayenne"): (
        Generation(4, ("E4",), (24952392,)),
        Generation(3, ("E3",), (21080912, 23578144)),
        Generation(2, ("958", "92A"), (6136680, 20187210)),
    ),
    ("Porsche", "Macan"): (
        Generation(2, (), (23846935,)),
        Generation(1, ("95B",), (20072746, 21399178, 22979035)),
    ),
    ("Porsche", "Panamera"): (
        Generation(3, ("972",), (23777415,)),
        Generation(2, ("971",), (20806553, 22481288)),
        Generation(1, ("970",), (4687939, 9364611)),
    ),
    ("Porsche", "911"): (
        Generation(8, ("992",), (21441255, 23977697)),
        Generation(7, ("991",), (8278524, 20685906)),
        Generation(6, ("997",), (3480760, 2308676)),
    ),
    ("Land Rover", "Range Rover"): (
        Generation(5, ("L460",), (23093220,)),
        Generation(4, ("L405",), (8454755, 21128050)),
        Generation(3, ("L322",), (4721375, 2307400, 5057430)),
    ),
    ("Land Rover", "Range Rover Sport"): (
        Generation(3, ("L461",), (23275510,)),
        Generation(2, ("L494",), (9337173, 21123159)),
    ),
    ("Land Rover", "Range Rover Velar"): (Generation(1, ("L560",), (20945169, 23547044)),),
    ("Land Rover", "Range Rover Evoque"): (Generation(2, ("L551",), (21434001, 23631893)),),
    ("Land Rover", "Discovery"): (
        Generation(5, ("L462",), (20846915, 22617266)),
        Generation(4, ("L319",), (5057280, 20102736)),
    ),
    ("Land Rover", "Defender"): (
        Generation(2, (), (21667063,)),
        Generation(1, (), (21038197, 2307406)),
    ),
    ("Lexus", "RX"): (
        Generation(5, ("AL30", "ALA10", "ALH10"), (23441037,)),
        Generation(4, ("AL20",), (20526067, 21662808)),
    ),
    ("Lexus", "LX"): (
        Generation(4, ("J300",), (23104400,)),
        Generation(3, ("J200",), (2307467, 7962034, 20673952)),
    ),
    ("Lexus", "GX"): (
        Generation(3, ("J250",), (23622670,)),
        Generation(2, ("J150",), (6093543, 20038320, 21660312)),
    ),
    ("Lexus", "NX"): (
        Generation(2, ("AZ20",), (22985511,)),
        Generation(1, (), (20158577, 21131043)),
    ),
    ("Lexus", "ES"): (
        Generation(7, ("XZ10",), (21328546, 22996227, 24040357)),
        Generation(6, ("XV60",), (8454700, 20531507)),
    ),
    ("Volvo", "XC90"): (Generation(2, (), (20228874, 21552979, 24005966)),),
    ("Volvo", "XC60"): (
        Generation(2, (), (20950306, 22991119, 24064257, 25125736)),
        Generation(1, (), (3620834, 20012324)),
    ),
    ("Li Auto", "L9"): (
        Generation(2, (), (24994362,)),
        Generation(1, (), (23368729, 23907904)),
    ),
    ("Li Auto", "L7"): (Generation(1, (), (23519273, 23907357)),),
    ("Voyah", "Free"): (Generation(1, (), (23256586, 23688618, 24088497)),),
    ("Tank", "300"): (Generation(1, (), (23321442, 24067977, 25081201)),),
    ("Tank", "500"): (Generation(1, (), (23321739, 24913720)),),
    ("Exeed", "VX"): (Generation(1, (), (23115309, 23572185, 24071060)),),
    ("Exeed", "TXL"): (Generation(1, (), (22553020, 23096514, 23951773)),),
    ("Volkswagen", "Touareg"): (
        Generation(3, ("CR",), (21276641, 23604235)),
        Generation(2, ("NF",), (6261925, 20197631)),
    ),
    ("Bentley", "Bentayga"): (Generation(1, (), (20687587, 22418297)),),
    ("Bentley", "Continental GT"): (
        Generation(4, (), (23989125,)),
        Generation(3, (), (21081076,)),
        Generation(2, (), (7322931, 20542082)),
        Generation(1, (), (2305502,)),
    ),
    ("Cadillac", "Escalade"): (
        Generation(5, ("GMT 1XX",), (21790497, 23997301)),
        Generation(4, (), (20226379,)),
        Generation(3, ("GMT900",), (2305757,)),
    ),
    ("Infiniti", "QX80"): (
        Generation(2, ("Z63",), (23910912,)),
        Generation(1, ("Z62",), (20183255, 20291072, 21152977, 23142197)),
    ),
    ("Zeekr", "001"): (Generation(1, (), (23280062, 23888277, 24926287)),),
}

_BY_MODEL = {
    (brand, model_comparison_key(brand, model)): entries
    for (brand, model), entries in _GENERATIONS.items()
}


def model_generations(brand: str, model: str) -> tuple[Generation, ...]:
    """Возвращает только поколения запрошенной модели или семейства Lexus.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: Поколения указанной модели.
    """
    key = model_comparison_key(brand, model)
    if brand == "Lexus":
        key = lexus_model_family(key) or key
    return _BY_MODEL.get((brand, key), ())
