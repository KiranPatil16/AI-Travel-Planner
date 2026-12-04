"""Searchable destination directory for all Indian states and Union Territories."""

INDIA_ADMINISTRATIVE_UNITS = [
    {"name": "Andhra Pradesh", "type": "State", "capital": "Amaravati", "destinations": ["Visakhapatnam", "Tirupati", "Vijayawada", "Araku Valley", "Rajahmundry"]},
    {"name": "Arunachal Pradesh", "type": "State", "capital": "Itanagar", "destinations": ["Itanagar", "Tawang", "Ziro", "Bomdila", "Pasighat"]},
    {"name": "Assam", "type": "State", "capital": "Dispur", "destinations": ["Guwahati", "Kaziranga", "Majuli", "Sivasagar", "Tezpur"]},
    {"name": "Bihar", "type": "State", "capital": "Patna", "destinations": ["Patna", "Bodh Gaya", "Rajgir", "Nalanda", "Vaishali"]},
    {"name": "Chhattisgarh", "type": "State", "capital": "Raipur", "destinations": ["Raipur", "Jagdalpur", "Chitrakote Falls", "Sirpur", "Mainpat"]},
    {"name": "Goa", "type": "State", "capital": "Panaji", "destinations": ["Panaji", "North Goa", "South Goa", "Margao", "Vasco da Gama"]},
    {"name": "Gujarat", "type": "State", "capital": "Gandhinagar", "destinations": ["Ahmedabad", "Statue of Unity", "Dwarka", "Somnath", "Kutch", "Vadodara"]},
    {"name": "Haryana", "type": "State", "capital": "Chandigarh", "destinations": ["Gurugram", "Kurukshetra", "Panipat", "Morni Hills", "Faridabad"]},
    {"name": "Himachal Pradesh", "type": "State", "capital": "Shimla", "destinations": ["Shimla", "Manali", "Dharamshala", "Spiti Valley", "Kullu", "Dalhousie"]},
    {"name": "Jharkhand", "type": "State", "capital": "Ranchi", "destinations": ["Ranchi", "Deoghar", "Netarhat", "Jamshedpur", "Betla National Park"]},
    {"name": "Karnataka", "type": "State", "capital": "Bengaluru", "destinations": ["Bengaluru", "Mysuru", "Hampi", "Coorg", "Gokarna", "Chikkamagaluru", "Badami"]},
    {"name": "Kerala", "type": "State", "capital": "Thiruvananthapuram", "destinations": ["Kochi", "Munnar", "Alappuzha", "Wayanad", "Kozhikode", "Kovalam", "Thekkady"]},
    {"name": "Madhya Pradesh", "type": "State", "capital": "Bhopal", "destinations": ["Bhopal", "Indore", "Khajuraho", "Ujjain", "Gwalior", "Jabalpur", "Sanchi"]},
    {"name": "Maharashtra", "type": "State", "capital": "Mumbai", "destinations": ["Mumbai", "Pune", "Nashik", "Mahabaleshwar", "Aurangabad", "Lonavala", "Ratnagiri"]},
    {"name": "Manipur", "type": "State", "capital": "Imphal", "destinations": ["Imphal", "Loktak Lake", "Bishnupur", "Ukhrul", "Moirang"]},
    {"name": "Meghalaya", "type": "State", "capital": "Shillong", "destinations": ["Shillong", "Cherrapunji", "Dawki", "Mawlynnong", "Nongriat"]},
    {"name": "Mizoram", "type": "State", "capital": "Aizawl", "destinations": ["Aizawl", "Lunglei", "Champhai", "Serchhip", "Reiek"]},
    {"name": "Nagaland", "type": "State", "capital": "Kohima", "destinations": ["Kohima", "Dimapur", "Mokokchung", "Mon", "Dzukou Valley"]},
    {"name": "Odisha", "type": "State", "capital": "Bhubaneswar", "destinations": ["Bhubaneswar", "Puri", "Konark", "Chilika Lake", "Cuttack", "Similipal"]},
    {"name": "Punjab", "type": "State", "capital": "Chandigarh", "destinations": ["Amritsar", "Ludhiana", "Patiala", "Anandpur Sahib", "Pathankot"]},
    {"name": "Rajasthan", "type": "State", "capital": "Jaipur", "destinations": ["Jaipur", "Udaipur", "Jodhpur", "Jaisalmer", "Pushkar", "Mount Abu", "Bikaner"]},
    {"name": "Sikkim", "type": "State", "capital": "Gangtok", "destinations": ["Gangtok", "Pelling", "Lachung", "Yuksom", "Namchi"]},
    {"name": "Tamil Nadu", "type": "State", "capital": "Chennai", "destinations": ["Chennai", "Madurai", "Ooty", "Kodaikanal", "Rameswaram", "Thanjavur", "Kanyakumari"]},
    {"name": "Telangana", "type": "State", "capital": "Hyderabad", "destinations": ["Hyderabad", "Warangal", "Nizamabad", "Khammam", "Bhadrachalam"]},
    {"name": "Tripura", "type": "State", "capital": "Agartala", "destinations": ["Agartala", "Unakoti", "Neermahal", "Udaipur", "Jampui Hills"]},
    {"name": "Uttar Pradesh", "type": "State", "capital": "Lucknow", "destinations": ["Lucknow", "Agra", "Varanasi", "Prayagraj", "Ayodhya", "Mathura", "Jhansi"]},
    {"name": "Uttarakhand", "type": "State", "capital": "Dehradun", "destinations": ["Dehradun", "Rishikesh", "Haridwar", "Nainital", "Mussoorie", "Kedarnath", "Auli"]},
    {"name": "West Bengal", "type": "State", "capital": "Kolkata", "destinations": ["Kolkata", "Darjeeling", "Sundarbans", "Kalimpong", "Digha", "Shantiniketan"]},
    {"name": "Andaman and Nicobar Islands", "type": "Union Territory", "capital": "Sri Vijaya Puram", "destinations": ["Sri Vijaya Puram", "Swaraj Dweep", "Shaheed Dweep", "Baratang Island", "Havelock Island"]},
    {"name": "Chandigarh", "type": "Union Territory", "capital": "Chandigarh", "destinations": ["Chandigarh", "Sukhna Lake", "Rock Garden"]},
    {"name": "Dadra and Nagar Haveli and Daman and Diu", "type": "Union Territory", "capital": "Daman", "destinations": ["Daman", "Diu", "Silvassa"]},
    {"name": "National Capital Territory of Delhi", "type": "Union Territory", "capital": "New Delhi", "destinations": ["New Delhi", "Old Delhi", "Dwarka", "Mehrauli"]},
    {"name": "Jammu and Kashmir", "type": "Union Territory", "capital": "Srinagar (summer), Jammu (winter)", "destinations": ["Srinagar", "Jammu", "Gulmarg", "Pahalgam", "Sonamarg", "Patnitop"]},
    {"name": "Ladakh", "type": "Union Territory", "capital": "Leh", "destinations": ["Leh", "Nubra Valley", "Pangong Lake", "Kargil", "Zanskar"]},
    {"name": "Lakshadweep", "type": "Union Territory", "capital": "Kavaratti", "destinations": ["Kavaratti", "Agatti", "Bangaram Island", "Minicoy"]},
    {"name": "Puducherry", "type": "Union Territory", "capital": "Puducherry", "destinations": ["Puducherry", "Karaikal", "Mahe", "Yanam", "Auroville"]},
]


def get_india_destination_directory():
    """Return searchable suggestions; entries do not guarantee verified attractions."""
    directory = []
    seen = set()

    for unit in INDIA_ADMINISTRATIVE_UNITS:
        entries = [
            (unit["name"], unit["type"]),
            (unit["capital"], "Capital"),
        ]
        entries.extend((place, "Destination") for place in unit["destinations"])

        for name, kind in entries:
            key = name.casefold().strip()
            if key in seen:
                continue
            seen.add(key)
            directory.append({
                "name": name,
                "type": kind,
                "state_or_ut": unit["name"],
                "administrative_unit_type": unit["type"],
            })

    return directory
